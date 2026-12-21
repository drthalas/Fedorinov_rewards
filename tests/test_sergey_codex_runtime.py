"""Private executor tests. No real API, deployment or release calls."""
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts.sergey_runtime import patch as saved, session, terminal
from scripts.sergey_delivery import DeliveryBlocked, DeliveryStore
from scripts.sergey_preview_executor import DynamicPreviewAdapter
from scripts.sergey_preview_checks import compare


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.p=dict(issue_id='ALE-900',base_head='a'*40,revision=1,branch='preview/'+'c'*32,
                    contract_hash='x'*64,draft_id='c'*32,description='Change label',tier='T1')
        self.name='backend/app/templates/view.html'
        self.before={self.name:b'<p>Old</p>'}
        self.after={self.name:b'<p>New</p>'}
        self.result=dict(browser_path='/page',expect_text='New',absent_text='Old',tests=[],
                         interactive=False,tier='T1',terminal_calls=2,status='ready')
        self.a=DynamicPreviewAdapter.__new__(DynamicPreviewAdapter)
        self.a.pilot=self.p
        self.a.folder=self.root/'build'
        self.a.folder.mkdir()

    def plan(self):
        return self.a.product_changes(self.before,self.after,self.result)

    def test_terminal_scope(self):
        ident='a'*64
        with patch.object(terminal.subprocess,'run') as proc:
            proc.return_value=subprocess.CompletedProcess([],0,b'ok',b'')
            terminal.execute(ident,'touch /work/ok')
            cmd=proc.call_args.args[0]
            self.assertIn(ident,cmd)
            self.assertNotIn('touch /work/ok',cmd)
            self.assertEqual(proc.call_args.kwargs['input'],b'touch /work/ok')
            for bad in ('--help','another','../bad'):
                with self.assertRaises(ValueError):terminal.execute(bad,'pwd')
        with patch.object(session,'docker',return_value=ident.encode()) as run,patch.object(session.subprocess,'run') as end:
            with session.workspace() as value:self.assertEqual(value,ident)
            self.assertIn('--network=none',run.call_args.args)
            self.assertIn('--read-only',run.call_args.args)
            self.assertIn('--cap-drop=ALL',run.call_args.args)
            self.assertFalse(any('mount' in a or '/Users' in a for a in run.call_args.args))
            self.assertEqual(end.call_args.args[0][-3:],['rm','-f',ident])

    def test_no_local_apps_and_only_terminal_approval(self):
        runner=Mock(config={'model':'chosen','mcp_servers':{'other':{}},'notify':['hidden']})
        cmd=' '.join(session.args('a'*64,runner,'empty','schema','result'))
        self.assertIn('--ignore-user-config',cmd)
        self.assertIn('--disable shell_tool',cmd)
        self.assertIn('workshop.tools.terminal.approval_mode',cmd)
        self.assertIn('chosen',cmd)
        self.assertNotIn('other',cmd)
        self.assertNotIn('hidden',cmd)

    def test_reject_unsafe_export(self):
        for name,kind in [('/tmp/other',tarfile.REGTYPE),('../out',tarfile.REGTYPE),('ok',tarfile.SYMTYPE),
                          ('ok',tarfile.LNKTYPE),('.git/config',tarfile.REGTYPE)]:
            data=io.BytesIO()
            with tarfile.open(fileobj=data,mode='w') as archive:
                entry=tarfile.TarInfo(name)
                entry.type=kind
                archive.addfile(entry)
            with self.assertRaises(RuntimeError):session.unpack(data.getvalue())

    def test_task_and_scope_fences(self):
        plan=self.plan()
        self.assertEqual(saved.materialize(self.p,plan,self.before),{self.name:'<p>New</p>'})
        for key in ('revision','base_head','contract_hash','issue_id','branch'):
            with self.assertRaisesRegex(RuntimeError,'mini_job_binding_mismatch'):
                saved.materialize({**self.p,key:'something else'},plan,self.before)
        for path in ('backend/app/services/updater.py','backend/app/db.py','scripts/sergey_candidate.py',
                     'backend/app/services/workspace.py','tests/test_about_release_2041.py','.env','../outside'):
            self.after={self.name:b'New',path:b'unsafe'}
            with self.assertRaises(RuntimeError):self.plan()
        for value in (b'DELETE FROM person',b'<script>fetch(url)</script>'):
            self.after={self.name:value}
            with self.assertRaises(RuntimeError):self.plan()

    def test_new_test_and_label_update_only(self):
        test='tests/test_display.py'
        self.before[test]=b"assert 'Old' in html"
        self.after[test]=b"assert 'New' in html"
        self.after['tests/test_new.py']=b"assert True"
        self.assertEqual(self.plan()['new_tests'],[test,'tests/test_new.py'])
        for value in (b'assert True',b"assert 'New' not in html",b"assert 'Other' in html"):
            self.after[test]=value
            with self.assertRaises(RuntimeError):self.plan()
        compare({'a':'passed','new':'passed'},{'a':'passed'})
        for value in ('skipped','failure:123'):
            with self.assertRaisesRegex(RuntimeError,'preview_regression'):
                compare({'a':'passed','new':value},{'a':'passed'})

    def test_more_than_twelve_files_and_service(self):
        for i in range(16):
            self.after[f'backend/app/services/display_{i}.py']=b'def render():return 1'
        plan=self.plan()
        self.assertEqual(len(plan['edits']),17)
        with patch.object(session,'base_files',return_value=self.before):
            self.assertEqual(self.a.read_proposal(None,plan)[3],'T3')

    def simulate(self,outputs,reviews):
        a=self.a
        a.guard=Mock()
        a.state=DeliveryStore(self.root/'temp.sqlite')
        self.addCleanup(a.state.db.close)
        a.runner=Mock()
        a.config=dict(accepted_base_head=self.p['base_head'])
        a.command=Mock()
        a.git=Mock(return_value='')
        a.progress=Mock()
        a.focused=Mock(return_value={'ok':True})
        a.model=Mock(side_effect=reviews)
        self.dest=a.folder/'plan-r1.json'
        self.develop=Mock(side_effect=outputs)
        for obj,key,value in [(session,'base_files',Mock(return_value=self.before)),(session,'develop',self.develop)]:
            p=patch.object(obj,key,value)
            p.start()
            self.addCleanup(p.stop)
        self.job=dict(id='TEMP')

    def test_rejected_protected_test_is_discarded_and_rewritten(self):
        protected='tests/test_ale546_workspace.py'
        self.before[protected]=b'assert original'
        self.after[protected]=self.before[protected]
        invalid={**self.after,protected:b'assert False'}
        self.simulate([(self.result,invalid),(self.result,self.after)],
                      [dict(within_task=True,protected=False,tier='T2',qa_ok=True,reason='ok')])
        self.a.engineer(self.job,self.root,self.dest)
        self.assertEqual(self.develop.call_count,2)
        self.assertEqual(self.develop.call_args.args[2],self.before)
        self.assertIn(protected,self.develop.call_args.args[3])
        self.assertNotIn('assert False',(self.a.folder/'codex-0.json').read_text())
        self.assertEqual([x['path'] for x in json.loads(self.dest.read_text())['edits']],[self.name])
        self.assertEqual(self.a.state.operation('TEMP','codex_verified')['body']['attempt'],2)
        self.a.focused.assert_called_once()

    def test_qa_rejection_returns_evidence_and_never_asks_owner(self):
        self.p['tier']='T3'
        new='tests/test_new.py'
        self.after[new]=b'def test_new(): assert 1'
        better={**self.after,new:b'def test_new(): assert 2'}
        self.simulate([(self.result,self.after),(self.result,better)],
            [dict(within_task=True,protected=False,qa_ok=False,reason='Cover the second profile',tier='T3'),
             dict(within_task=True,protected=False,qa_ok=True,reason='ok',tier='T3')])
        with patch.object(session,'replay',return_value=dict(new_tests=[new])) as replay:
            self.a.engineer(self.job,self.root,self.dest)
        self.assertEqual(replay.call_count,2)
        self.assertEqual(self.develop.call_args.args[2],self.after)
        self.assertIn('Cover the second profile',self.develop.call_args.args[3])
        self.assertIn('isolated_replay',self.a.model.call_args.args[0])
        self.assertIn(new,self.a.model.call_args.args[0])
        self.assertEqual(self.a.focused.call_args.args[3],'T3')
        self.assertEqual(self.a.state.operation('TEMP','codex_verified')['body']['tier'],'T3')

    def test_rejected_diff_cannot_be_approved_by_repeating_it(self):
        self.simulate([(self.result,self.after),(dict(self.result,expect_text='Another check'),self.after)],
            [dict(within_task=False,protected=False,tier='T2',qa_ok=True,reason='out of scope')])
        for _ in range(2):
            with self.assertRaisesRegex(DeliveryBlocked,'codex_scope_rejected'):
                self.a.engineer(self.job,self.root,self.dest)
        self.a.model.assert_called_once()
        self.a.focused.assert_not_called()
        self.assertEqual(self.develop.call_count,2)
        self.assertEqual(self.develop.call_args.args[2],self.before)
        self.assertFalse(self.dest.exists())
        self.assertIsNone(self.a.state.operation('TEMP','codex_verified'))

    def test_no_protected_payload_persisted_after_exhaustion(self):
        bad={**self.after,'backend/app/services/updater.py':b'unsafe'}
        self.simulate([(self.result,bad)]*2,[])
        with self.assertRaisesRegex(DeliveryBlocked,'protected_or_invalid_product_path'):
            self.a.engineer(self.job,self.root,self.dest)
        self.assertEqual(self.develop.call_count,2)
        self.a.model.assert_not_called()
        self.a.focused.assert_not_called()
        self.assertIsNone(self.a.state.operation('TEMP','codex_verified'))
        self.assertFalse(self.dest.exists())

    def test_transient_model_stop_resumes_without_reusing_old_base(self):
        self.p.update(resume='trusted-retry',resume_feedback='Start over')
        (self.a.folder/'codex-0.json').write_text('{"binding": {}}')
        self.simulate([RuntimeError('codex_failed'),(self.result,self.after)],
                 [dict(within_task=True,protected=False,qa_ok=True,tier='T1',reason='ok')])
        self.a.engineer(self.job,self.root,self.dest)
        self.assertEqual(self.develop.call_count,2)
        self.assertEqual(self.develop.call_args_list[0].args[3],'Start over')
        self.assertEqual((self.a.folder/'codex-0.json').read_text(),'{"binding": {}}')
        self.assertEqual(self.a.state.operation('TEMP','codex_verified')['body']['attempt'],2)

    def test_cancel_during_repair_cannot_create_receipt(self):
        self.simulate([(self.result,{**self.after,'.env':b'bad'}),(self.result,self.after)],[])
        self.a.guard.side_effect=[None,None,DeliveryBlocked('preview_issue_cancelled')]
        with self.assertRaisesRegex(DeliveryBlocked,'preview_issue_cancelled'):
            self.a.engineer(self.job,self.root,self.dest)
        self.assertEqual(self.develop.call_count,1)
        self.assertIsNone(self.a.state.operation('TEMP','codex_verified'))

    def test_repair_restart_and_exact_commit(self):
        a=self.a
        work=a.source_folder=self.root/'source'
        work.mkdir()
        def git(*args):
            return subprocess.check_output(['git',*args],cwd=work,text=True,stderr=subprocess.PIPE).strip()
        git('init','-q','-b',self.p['branch'])
        git('config','user.name','TEMP')
        git('config','user.email','temp@local.invalid')
        target=work/self.name
        target.parent.mkdir(parents=True)
        target.write_bytes(self.before[self.name])
        git('add','.')
        git('commit','-qm','base')
        self.p['base_head']=git('rev-parse','HEAD')
        remote=self.root/'remote.git'
        git('init','-q','--bare',str(remote))
        git('remote','add','origin',str(remote))
        a.config={'origin':'https://example.invalid'}
        a.guard=Mock()
        a.state=DeliveryStore(self.root/'state.sqlite')
        self.addCleanup(a.state.db.close)
        a.intake=Mock()
        a.intake.meta.return_value='1'
        a.runner=Mock()
        a.review=Mock(return_value=('T1','T1'))
        a.command=lambda args,cwd=None,timeout=None:subprocess.check_output(args,cwd=cwd,text=True,stderr=subprocess.PIPE)
        a.focused=Mock(side_effect=[RuntimeError('preview_page_missing'),{'ok':True}])
        guide=Mock()
        guide.request.side_effect=[DeliveryBlocked('codex_stage_unavailable'),{'action':'push_preview_and_verify_railway'}]
        a.state.worker=Mock(steward=guide)
        job={'id':'TEMP'}
        dest=a.folder/'plan-r1.json'
        with patch.object(session,'develop',side_effect=[(dict(self.result,browser_path='/wrong'),self.after),
                                                         (self.result,self.after)]) as run:
            a.engineer(job,work,dest)
            self.assertEqual(run.call_count,2)
            self.assertIn('preview_page_missing',run.call_args.args[-1])
            self.assertEqual(run.call_args.args[2],self.after)
        self.assertEqual(target.read_bytes(),self.before[self.name])
        dest.unlink()  # crash between durable verification and final plan rename
        row=dict(issue_id='id',active=1,contract_hash=self.p['contract_hash'])
        self.p['issue_uuid']='id'
        with patch('scripts.sergey_preview.confirmed_mini',return_value=True),patch('scripts.sergey_preview.row',return_value=row),patch('scripts.sergey_preview.job_id',return_value='TEMP'),patch.object(session,'develop',side_effect=AssertionError):
            body=a.implement(job)
            self.assertEqual(a.implement(job),body)
            self.assertEqual(guide.request.call_count,2)
            self.assertEqual(guide.request.call_args_list[0],guide.request.call_args_list[1])
            self.assertEqual(a.state.operation('TEMP','preview_push')['status'],'done')
            self.assertEqual(git('rev-list','--count','HEAD'),'2')
            self.assertEqual(git('rev-parse','HEAD'),body['source_head'])
            self.assertEqual(target.read_bytes(),self.after[self.name])
            self.assertEqual(a.focused.call_count,2)
            self.assertEqual(a.state.operation('TEMP','codex_verified')['body']['attempt'],2)
