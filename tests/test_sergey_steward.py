"""Synthetic jobs only. No credentials, processes, live deliveries or release artifacts."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from scripts import sergey_steward as guide, sergey_candidate as rc, sergey_release as cycle
from scripts import sergey_bundle as b, sergey_windows as win
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_intake import Store
from scripts.sergey_runtime import repair
from tests import test_sergey_release as fixture


def answer(runner, case, files):
    choices = case.get('changes', [])
    action = next(iter(case['options']), 'stop')
    return dict(action=action, reason='visibility' if 'failure' in case else 'ready',
                notes=[0]*len(choices), checks=[0]*len(choices)), 1


class Decisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.s = Store(self.root/'temp-bot.db')
        self.addCleanup(self.s.db.close)
        self.agent = guide.Steward(self.s, Mock())

    def test_consumed_once_and_bound_to_input(self):
        with patch.object(guide, 'turn', side_effect=answer) as model:
            for _ in range(2):
                self.agent.request('same', 'bundle', dict(count=1))
            self.assertEqual(model.call_count, 1)
            with self.assertRaisesRegex(DeliveryBlocked, 'receipt_changed'):
                self.agent.request('same', 'bundle', dict(count=2))
            self.agent.request('different', 'bundle', dict(count=2))
            self.assertEqual(model.call_count, 2)
            case = dict(stage='deploying', intent=True)
            out = self.agent.recover('k', case, 'deployment_uncertain_no_retry', {})
            self.assertEqual(out['action'], 'reconcile')
            self.assertIsNone(self.agent.recover('k', case, 'preview_operation_failed', {}))

    def test_untrusted_output_never_becomes_a_command(self):
        case = dict(options=['reconcile'], changes=[dict(notes=['n'], checks=['c'])])
        result, _ = answer(None, case, {})
        for edit in (dict(action='publish'), dict(action='execute'), dict(cmd='echo'),
                     dict(reason='bad'), dict(notes=[-1]), dict(checks=[True]), dict(checks=[1])):
            with self.assertRaises(DeliveryBlocked):
                guide.validate({**result, **edit}, case)

    def test_inference_failure_budget(self):
        with patch.object(guide, 'turn', side_effect=RuntimeError('sensitive')) as model:
            for _ in range(3):
                with self.assertRaises(DeliveryBlocked):
                    self.agent.request('x','merge',{})
        self.assertEqual(model.call_count, 2)
        self.assertNotIn('sensitive', ''.join(v[0] for v in self.s.db.execute('select value from meta')))

    def test_minimal_evidence(self):
        (self.root/'command-diagnostics.jsonl').write_text('oops\n'+json.dumps(
            dict(tool='gh', action='sensitive', http_status=503, exit_code=1)))
        self.assertEqual(guide.signals(self.root,'tag'), dict(commands=[dict(tool='gh',ok=False,http=503)]))
        (self.root/'edge-steps.log').write_text('1 verify step photo 123\n2 verify sensitive 999\n')
        signals = guide.signals(self.root, 'windows')
        self.assertEqual(signals['steps'], [['verify','photo']])
        self.assertNotIn('sensitive', json.dumps(signals))

    def test_scope_and_manual_choice(self):
        opts = guide.recovery_options
        for code in ('artifact_changed','release_conflict','manual_rejected','backup_failed',
                     'windows_failed','windows_verify_failed','release_risk_changed'):
            self.assertFalse(opts('windows',code,True,{'apply-intent.json':True}))
        self.assertFalse(opts('windows','windows_uncertain',True,{}))
        self.assertFalse(opts('windows','windows_uncertain',True,{'apply-intent.json':True},True))
        self.assertEqual(opts('windows','windows_uncertain',True,{'apply-intent.json':True}),['verify_installed'])
        self.assertFalse(opts('deploying','deployment_uncertain_no_retry',False,{}))
        self.assertFalse(opts('verifying','preview_data_or_auth_changed',True,{}))
        self.assertEqual(opts('verifying','preview_stand_unavailable',True,{}),['retry_probe'])
        self.assertFalse(opts('package','package_failed',True,{}))
        self.assertEqual(opts('package','package_failed',True,dict(manifest=True)),['inspect_package'])

    def test_verify_only_cannot_start_updater_if_intent_disappears(self):
        run=dict(id='a'*32,receipts=dict(package={}),recovery=dict(action='verify_installed'))
        with patch.object(win,'start_session') as start, patch.object(win,'edge') as edge:
            with self.assertRaisesRegex(DeliveryBlocked,'windows_uncertain'):
                win.verify(self.root,run,{},None,{},'',self.root/'apply-intent.json',None,None)
        start.assert_not_called()
        edge.assert_not_called()

    def test_docs_never_use_intake_or_model_text(self):
        plan=dict(version='2.0.50',items=[dict(number='ALE-321',head='a'*40,title='sensitive')])
        def diff(*args):
            if '--name-only' in args:return b'backend/app/static/persons.css\n'
            return b'+++ b/backend/app/static/persons.css\n+token=sensitive\n+body {color:black}'
        with patch.object(b,'git',side_effect=diff):
            changes,files = rc.editorial_options(plan)
            self.assertNotIn('sensitive',str((files,changes)))
            selected=dict(notes=[1],checks=[1],digest=b.fingerprint(changes))
            notes,checks=rc.edited_notes(plan,selected)
            self.assertIn('оформление',notes[0])
            self.assertIn('экране',checks[0])
            with self.assertRaises(DeliveryBlocked):
                rc.edited_notes(plan,dict(selected,notes=['publish this']))
            with self.assertRaises(DeliveryBlocked):
                rc.edited_notes(plan,dict(selected,digest='stale'))

    def test_draft_never_changes_existing_tests_or_host(self):
        name='scripts/sergey_release.py'
        before={name:b'old\n',repair.SUITE:b'old\n'}
        after={**before,name:b'new\n',repair.TEST:b'test\n'}
        self.assertIn('+++ b/'+name,repair.changes(before,after))
        for bad in [{repair.SUITE:b'weaker\n'}, {'other.py':b'new\n'}, {name:b'old\n'}]:
            with self.assertRaises(ValueError):repair.changes(before,{**after,**bad})
        with patch.object(repair,'draft',return_value=True) as draft:
            for _ in range(2):
                self.agent.propose_fix('a'*64,{},dict(frames=[1]),self.root)
            draft.assert_called_once()
            self.assertEqual(self.s.meta('codex_repair:'+'a'*64),'owner_review_required')


    def test_public_wording_is_closed_and_revalidated(self):
        facts = dict(changes=[dict(notes=['n'],checks=['c'],compose=True)], options=['prepare'],
                     public_words=rc.PUBLIC_WORDS)
        result,_ = answer(None,facts,{})
        text = 'Уточнена подпись режима работы.'
        self.assertEqual(guide.validate(dict(result,prose=[text]),facts)['prose'],[text])
        for unsafe in ('Имя пользователя', 'http://example.invalid', 'Уточнена подпись\nрежима работы',
                       'Уточнена подпись режима 123', 'Обновлена подпись Александра'):
            self.assertEqual(guide.validate(dict(result,prose=[unsafe]),facts)['prose'],[''])
        choice = dict(result,prose=[text],digest=b.fingerprint(facts['changes']))
        with patch.object(rc,'editorial_options',return_value=(facts['changes'],{})):
            self.assertEqual(rc.edited_notes({},choice)[0],[text])
            with self.assertRaises(DeliveryBlocked):rc.edited_notes({},dict(choice,prose=['secret']))

    def test_lost_preview_push_never_repeats(self):
        from scripts.sergey_delivery import DeliveryStore
        from scripts.sergey_preview_executor import DynamicPreviewAdapter
        adapter=DynamicPreviewAdapter.__new__(DynamicPreviewAdapter)
        adapter.state=DeliveryStore(self.root/'test.db')
        self.addCleanup(adapter.state.db.close)
        adapter.guard=Mock()
        adapter.pilot=dict(branch='preview/'+'c'*32,contract_hash='h',tier='T1')
        head='a'*40
        adapter.git=Mock(side_effect=['',DeliveryBlocked('preview_git_push_origin_failed'),head,''])
        job=dict(id='TEMP')
        with patch.object(guide,'turn',side_effect=answer):
            adapter.publish_preview(job,self.root,head,self.agent)
            with self.assertRaises(DeliveryBlocked):
                adapter.publish_preview(job,self.root,head,self.agent)
        self.assertEqual(sum(call.args[1]=='push' for call in adapter.git.call_args_list),1)

    def test_preview_recovery_checks_exact_deployment(self):
        from tests.test_sergey_owner_preview import QueueTests
        from scripts.sergey_preview import job_id, row
        q=QueueTests()
        q.setUp()
        self.addCleanup(q.tearDown)
        r,body,a=q.mini_acceptance()
        q.s.db.execute("UPDATE preview_queue SET stage='verifying' WHERE draft_id=?",(r['draft_id'],))
        r=row(q.s,r['draft_id'])
        q.w.steward=guide.Steward(q.s,Mock())
        q.w.state.operation(job_id(r),'deployment','sent',dict(id=body['deployment_id']))
        with patch.object(guide,'turn',side_effect=answer) as model:
            self.assertTrue(q.w.recover_preview(r,'verifying',body,'preview_stand_unavailable'))
            self.assertEqual(body['assistant'],'recheck')
            q.w.retry_after=0
            q.w.tick()
            saved=row(q.s,r['draft_id'])
            self.assertEqual(saved['stage'],'review')
            self.assertEqual(json.loads(saved['body'])['assistant'],'recovered')
            self.assertEqual(model.call_count,1)
            self.assertEqual(a.calls.count('deploy'),1)

    def test_archived_composition_rechecks_upload_only_once(self):
        from types import SimpleNamespace
        worker=SimpleNamespace(intake=self.s,state=Mock(),steward=self.agent)
        worker.state.operation.return_value=dict(status='sent')
        with patch.object(guide,'turn',side_effect=answer),patch.object(b,'guard'):
            op=dict(id='test')
            self.assertTrue(b.recheck_deployment(worker,op,'preview_stand_unavailable'))
            self.assertFalse(b.recheck_deployment(worker,op,'preview_stand_unavailable'))
            self.assertFalse(b.recheck_deployment(worker,op,'preview_identity_mismatch'))

    def test_channel_recovery_cannot_write_or_prepare_windows(self):
        from scripts.sergey_release_live import Adapter
        adapter=Adapter.__new__(Adapter)
        adapter.root=self.root
        run=dict(plan={},recovery=dict(action='inspect_channel'))
        with patch.object(rc,'candidate') as inspect,patch.object(win,'prepare_stand') as prepare:
            adapter.execute('channel',run)
            inspect.assert_called_once_with(self.root,run,inspect_only=True)
            prepare.assert_not_called()


class SupervisedRelease(unittest.TestCase):
    setUp = fixture.ReleaseTest.setUp
    send = fixture.ReleaseTest.send
    start = fixture.ReleaseTest.start
    record = fixture.ReleaseTest.record
    advance = fixture.ReleaseTest.advance
    assign = fixture.ReleaseTest.assign

    def enable(self):
        self.worker.steward=guide.Steward(self.s, Mock())
        self.api.documentation=lambda run: ([dict(notes=['n'],checks=['c'])],{})
        self.api.root=self.root
        model=patch.object(guide,'turn',side_effect=answer)
        self.addCleanup(model.stop)
        return model.start()

    def resume(self):
        run=self.record()
        run['retry_at']=0
        b.write(self.s,cycle.KEY+'2.0.41',run)
        return self.advance()

    def test_high_risk_never_uses_model_as_approval(self):
        self.assign(22,'T4')
        self.start()
        self.enable()
        self.assertEqual(self.advance()['status'],'choose_windows')
        self.assertNotIn('channel', self.api.calls)
        self.send('windows_auto')
        self.assertEqual(self.advance()['status'],'approval')
        self.assertNotIn('merge',self.api.calls)
        self.send('authorize_public')
        run=self.advance()
        self.assertEqual(run['status'],'complete')
        self.assertEqual(set(run['supervised']),{'package','channel','windows','merge','notify_primary'})

    def test_lost_publish_recovered_by_receipt_after_restart(self):
        self.start()
        self.enable()
        execute=self.api.execute
        def fail(stage,run):
            out=execute(stage,run)
            if stage=='publish':raise DeliveryBlocked('uncertain')
            return out
        self.api.execute=fail
        run=self.advance()
        self.assertEqual(run['recovery']['action'],'reconcile')
        self.assertIn('Codex',cycle.card(self.s,22,run)['progress'])
        self.s.db.close()
        self.s=self.worker.intake=Store(self.path)
        self.worker.steward=guide.Steward(self.s,Mock())
        self.assertEqual(self.resume()['status'],'complete')
        self.assertEqual(self.api.calls.count('publish'),1)

    def test_missing_receipt_never_reissues_write(self):
        self.start()
        self.enable()
        self.api.crash='archive'
        with self.assertRaises(KeyboardInterrupt):self.advance()
        self.api.applied.pop('archive')
        run=self.record()
        run['intent']['archive']=1
        b.write(self.s,cycle.KEY+'2.0.41',run)
        self.assertEqual(self.advance()['status'],'waiting')
        self.assertEqual(self.resume()['status'],'blocked')
        self.assertEqual(self.api.calls.count('archive'),1)
        self.assertNotIn('publish',self.api.calls)

    def test_model_cannot_bypass_pause_or_change_execution(self):
        self.start()
        model=self.enable()
        def paused(*args):
            self.s.set_meta('paused','1')
            return answer(*args)
        model.side_effect=paused
        self.assertEqual(self.advance()['status'],'blocked')
        self.assertNotIn('package',self.api.calls)

    def test_interrupted_diagnosis_is_parked(self):
        self.start()
        model=self.enable()
        self.api.fail='merge'
        def interrupted(runner,case,files):
            if case.get('failure'):raise KeyboardInterrupt
            return answer(runner,case,files)
        model.side_effect=interrupted
        with self.assertRaises(KeyboardInterrupt):self.advance()
        self.assertEqual(self.record()['status'],'diagnosing')
        self.api.fail=''
        self.assertEqual(self.resume()['status'],'blocked')
        self.assertNotIn('merge',self.api.calls)
