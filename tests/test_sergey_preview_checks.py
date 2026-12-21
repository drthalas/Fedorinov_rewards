"""Regression coverage for the Mini App's private product tester."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import sergey_preview_checks as checks
from scripts.sergey_analyst import AnalysisError, CodexAnalyst
from scripts.sergey_delivery import DeliveryBlocked
from scripts.sergey_preview import ready_message, stop_reason
from scripts.sergey_preview_executor import page_catalog, proposed_files, template_route


class PreviewTesterTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()

    def test_synthetic_files_only(self):
        upload=dict(action='upload',role='file',name='Excel',value='persons.xlsx')
        plan=dict(browser_path='/persons/import',browser_actions=[upload])
        checks.validate_route(plan)
        for step in (dict(upload,value='/tmp/persons.xlsx'),dict(upload,value='../../private'),
                     dict(upload,action='click'),dict(upload,role='link'),{},None):
            with self.assertRaisesRegex(RuntimeError,'unsafe_browser_action'):
                checks.validate_route(dict(plan,browser_actions=[step]))

    def test_private_environment(self):
        with patch.dict(os.environ,{'EXAMPLE_CREDENTIAL':'ignore','REWARDS_DB_PATH':'real','PYTHONPATH':'outside'}):
            env=checks.temp_env(self.root,'')
        self.assertNotIn('EXAMPLE_CREDENTIAL',env)
        self.assertNotIn('PYTHONPATH',env)
        self.assertEqual(env['UPDATE_CHECK_ENABLED'],'false')
        for k in ('REWARDS_DB_PATH','REWARDS_DATA_DIR','APP_INSTALL_DIR','HOME','TMPDIR'):
            self.assertTrue(Path(env[k]).is_relative_to(self.root))

    def test_snapshot_and_real_parent_are_independent(self):
        work=self.root/'work'
        work.mkdir()
        def git(*args):
            return subprocess.check_output(['git',*args],cwd=work,text=True).strip()
        git('init','-q')
        (work/'test.py').write_text('before')
        (work/'.env').write_text('excluded')
        (work/'data').mkdir()
        (work/'data/fake').write_text('excluded')
        git('add','test.py','.env','data/fake')
        git('-c','user.name=TEMP','-c','user.email=test@example.invalid','commit','-qm','base')
        base=git('rev-parse','HEAD')
        (work/'test.py').write_text('after')
        (work/'ignored').write_text('excluded')
        (work/'new.py').write_text('reviewed')
        before=self.root/'base'
        after=self.root/'after'
        checks.snapshot(work,after,dict(edits=[dict(path='new.py')]))
        checks.base_snapshot(work,before,base)
        self.assertEqual(sorted(p.name for p in after.iterdir()),['new.py','test.py'])
        self.assertEqual([p.name for p in before.iterdir()],['test.py'])
        self.assertEqual((before/'test.py').read_text(),'before')
        self.assertEqual((after/'test.py').read_text(),'after')
        (work/'link').symlink_to(work/'.env')
        with self.assertRaisesRegex(RuntimeError,'preview_snapshot_invalid'):
            checks.snapshot(work,after,dict(edits=[dict(path='link')]))

    def test_no_silent_regression_or_new_skip(self):
        old={'known':'failure:old','passed':'passed','skip':'skipped'}
        checks.compare(dict(old),old)
        checks.compare(dict(old,known='passed'),old)
        for changed in (dict(old,known='failure:new'),dict(old,passed='skipped'),dict(old,passed='error:new'),
                        dict(old,skip='failure:unexpected'),{'passed':'passed'}):
            with self.assertRaisesRegex(RuntimeError,'preview_regression|preview_suite_changed'):
                checks.compare(changed,old)
        self.assertIn('56',ready_message(dict(identifier='ALE-900',body=json.dumps({'preview_baseline_failures':56}))))

    def test_only_volatile_response_is_normalized(self):
        def signature(expected,stamp):
            return checks.failure_signature(f"test.py:56\nE   AssertionError: '{expected}' not found in '<!doctype html>{stamp}'",self.root)
        self.assertEqual(signature('one',123),signature('one',456))
        self.assertNotEqual(signature('one',123),signature('two',123))

    def test_html_failure_signature_keeps_cause_expected_template_and_traceback(self):
        for head in ("unexpectedly found in '<!doctype html>",'not found in \'{% extends "base.html" %}'):
            def sig(tail,head=head,expected='label',where='file.py:12'):
                return checks.failure_signature(f"{where}\nE   AssertionError: '{expected}' {head}{tail}'",self.root)
            self.assertEqual(sig('page'),sig('changed page'))
            self.assertNotEqual(sig('page'),sig('page',expected='other'))
            self.assertNotEqual(sig('page'),sig('page',where='file.py:13'))
            self.assertNotEqual(sig('page'),sig('page',head=head.replace('base.html','other.html').replace('unexpectedly ','not ')))
        self.assertNotEqual(sig('one',head="not found in '"),sig('two',head="not found in '"))

    def test_regression_hints_are_bounded_and_do_not_relay_diagnostics(self):
        import contextlib,io
        (self.root/'results.xml').write_text("""<testsuite>
            <testcase classname="tests.test_menu.Menu" name="test_label">
            <failure message="AttributeError: 'Settings' object has no attribute 'data_dir'">private</failure></testcase>
            <testcase classname="tests.test_menu.Menu" name="test_label[private]"><failure/></testcase>
            </testsuite>""")
        test='tests.test_menu.Menu.test_label'
        stderr=io.StringIO()
        with contextlib.redirect_stderr(stderr),self.assertRaisesRegex(RuntimeError,'preview_regression'):
            checks.compare({test:'error:new',test+'[private]':'error:new'},{test:'passed'},self.root)
        runner=CodexAnalyst.__new__(CodexAnalyst)
        runner._lock=threading.Lock()
        runner._stopping=False
        with patch('scripts.sergey_analyst.subprocess.Popen') as popen:
            popen.return_value.communicate.return_value=('',stderr.getvalue()+'TEMP_TEST tests.test_bad.a private\nRuntimeError: preview_regression\n')
            popen.return_value.returncode=1
            with self.assertRaisesRegex(AnalysisError,'^preview_regression$') as result:
                runner.run([sys.executable,'sergey_preview_checks.py'],timeout=3)
            self.assertEqual(result.exception.hint,'TEMP_TEST '+test+' AttributeError missing_attribute=data_dir')

    def test_maintenance_text_cannot_change_handler(self):
        path='backend/app/templates/enrichment_statistics.html'
        before={path:'<button type="button">Скачать</button>'}
        _,_,tier=proposed_files(self.root,[dict(path=path,old='Скачать',new='Выгрузить')],before)
        self.assertEqual(tier,'T1')
        with self.assertRaises(DeliveryBlocked):
            proposed_files(self.root,[dict(path=path,old='type="button"',new='type="submit"')],before)

    def test_registered_urls_and_bounded_path_correction(self):
        routers=self.root/'backend/app/routers'
        routers.mkdir(parents=True)
        (routers.parent/'main.py').write_text('app.include_router(test.router)')
        (routers/'test.py').write_text("""router=APIRouter()
BASE='/import'
@router.get(BASE+'/statistics')
def page(request):
    return templates.TemplateResponse(request,'stats.html',{})
@router.get('/different')
def other():pass
""")
        path='backend/app/templates/stats.html'
        originals={path:'<p>Text</p>'}
        plan=dict(browser_path='/guess',edits=[dict(path=path,old='Text')],browser_actions=[])
        self.assertIn('/import/statistics',page_catalog(self.root))
        self.assertEqual(template_route(self.root,plan,originals),'/import/statistics')
        for route in ('/different','/guess?tab=about','/updates/apply','//outside'):
            self.assertIsNone(template_route(self.root,dict(plan,browser_path=route),originals))
        self.assertIsNone(template_route(self.root,plan,{path:'Other'}))

    def test_worker_diagnostics_do_not_forward_product_output(self):
        runner=CodexAnalyst.__new__(CodexAnalyst)
        runner._lock=threading.Lock()
        runner._stopping=False
        for code in ('preview_regression','preview_page_missing','preview_browser_timeout','preview_removed_text_present','arbitrary'):
            with patch('scripts.sergey_analyst.subprocess.Popen') as popen:
                popen.return_value.communicate.return_value=('','private detail\nRuntimeError: '+code+'\n')
                popen.return_value.returncode=1
                expected='preview_checks_failed' if code=='arbitrary' else code
                with self.assertRaisesRegex(AnalysisError,'^'+expected+'$'):
                    runner.run([sys.executable,'sergey_preview_checks.py'],timeout=3)
                self.assertNotIn('private',stop_reason(expected))
                self.assertNotIn('дополнительная проверка',stop_reason(expected))

    def test_both_high_tiers_use_full_discovery_even_on_static_page(self):
        plan=dict(tests=[],browser_path='/about')
        for tier in ('T3','T4'):
            with patch.object(checks,'test_report',return_value={'sample':'passed'}) as report:
                results=checks.tests(self.root,self.root,self.root,'',plan,tier,'f'*40)
                self.assertEqual(results['tests'],1)
                self.assertEqual(report.call_args.args[3],['tests'])
