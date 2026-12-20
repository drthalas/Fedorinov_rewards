import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import sergey_linear_archive as ar, sergey_mini_flow as flow
from scripts.sergey_intake import Store
from tests.test_sergey_bundle import fixture


def issue(n):
    def links():
        return dict(nodes=[],pageInfo=dict(hasNextPage=False))
    return dict(id=str(n),identifier='ALE-'+str(n),title='Старая подпись',archivedAt=None,trashed=None,
                updatedAt=f'2020-01-{n%28+1:02d}T00:00:00.000Z',
                project=dict(id=ar.PROJECT_ID),team=dict(id=ar.TEAM_ID),cycle=None,
                state=dict(type='completed'),parent=None,children=links(),releases=links(),
                relations=links(),inverseRelations=links())


class Api:
    def __init__(self,n):
        self.items={str(i):issue(i) for i in range(n)}
        self.writes=[]
        self.preflight=Mock()
        self.after=None
        self.before=None

    def call(self,query,p):
        if query==ar.LIST:
            pos=int(p['after'] or 0)
            rows=[i for i in self.items.values() if not i['archivedAt']]
            return dict(viewer=dict(id=ar.OWNER_LINEAR_ID),issues=dict(nodes=rows[pos:pos+50],
                        pageInfo=dict(hasNextPage=pos+50<len(rows),endCursor=str(pos+50))))
        i=self.items[p['id']]
        if query==ar.ONE:
            if self.before:self.before(i)
            return dict(issue=i)
        assert query==ar.ARCHIVE and 'trash:false' in query
        self.writes.append(p['id'])
        i['archivedAt']='2026-01-01'
        if self.after:self.after(i)
        return dict(issueArchive=dict(success=True,entity=i))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'temp-archive.db'
        self.s=Store(self.path)
        self.addCleanup(lambda:self.s.db.close())
        fixture(self.s)
        self.api=Api(241)
        self.send('manage')

    def send(self,cmd,user=22):
        state=flow.snapshot(self.s,user)
        self.payload=dict(command=cmd,id=str(uuid.uuid4()),version=state['version'])
        return flow.mutate(self.s,user,self.payload,release_reader=lambda:'2.0.41')

    def tick(self,v='2.0.42'):
        ar.tick(self.s,self.api,lambda:v)

    def test_isolated_archive_key_no_fallback_or_other_mutations(self):
        path=self.path.with_name('linear-archive.json')
        api=ar.ArchiveClient(path)
        with self.assertRaises(PermissionError):api.preflight()
        token='lin_api_'+'dummy'*6
        with patch.object(ar.Linear,'preflight'),patch.object(ar.Linear,'call') as call:
            ar.install_archive_key(path,token)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertEqual(api._client().token,token)
            api.call(ar.ARCHIVE,{'id':'synthetic'})
            with self.assertRaises(PermissionError):api.call('mutation { issueDelete }',{})
            call.assert_called_once_with(ar.ARCHIVE,{'id':'synthetic'})
            with self.assertRaises(PermissionError):ar.install_archive_key(path,token)
            with self.assertRaises(PermissionError):ar.install_archive_key(path.with_name('credentials.json'),token)
            path.chmod(0o644)
            with self.assertRaises(PermissionError):api.preflight()
            link=path.with_name('link.json')
            link.symlink_to(path)
            with self.assertRaises(PermissionError):ar.ArchiveClient(link).preflight()

    def test_owner_only_default_off_and_no_retroactive_work(self):
        self.tick()
        with self.assertRaises(flow.Invalid):self.send('manage',11)
        self.assertNotIn('auto_archive',self.send('bundle',11))
        with self.assertRaises(flow.Invalid):self.send('archive_on',11)
        self.assertTrue(self.send('archive_on')['auto_archive']['enabled'])
        self.tick('2.0.41')
        self.assertFalse(self.send('archive_off')['auto_archive']['enabled'])
        self.tick()
        self.api.preflight.assert_not_called()
        self.assertFalse(self.api.writes)

    def test_archive_only_in_development_settings(self):
        self.send('back')
        screen=self.send('bundle')
        self.assertNotIn('auto_archive',screen)
        with self.assertRaises(flow.Invalid):self.send('archive_on')
        self.send('back')
        settings=self.send('manage')
        self.assertIn('archive_on',[a['command'] for a in settings['actions']])
        self.send('archive_on')
        self.send('back')
        screen=self.send('bundle')
        self.assertNotIn('auto_archive',screen)
        with self.assertRaises(flow.Invalid):self.send('archive_off')
        self.send('back')
        self.assertTrue(self.send('manage')['auto_archive']['enabled'])

    def test_threshold_eligibility_sort_and_cap_per_version(self):
        self.send('archive_on')
        self.api=Api(240)
        self.tick()
        self.assertFalse(self.api.writes)
        self.api=Api(270)
        self.api.items['0']['children']['nodes']=[{'id':'child'}]
        self.api.items['28']['state']['type']='started'
        self.api.items['56']['updatedAt']='2099-01-01T00:00:00Z'
        self.api.items['84']['project']=None
        self.api.items['112']['relations']['nodes']=[dict(type='blocks')]
        self.api.items['140']['inverseRelations']['nodes']=[dict(type='related',issue=dict(state=dict(type='started')))]
        self.api.items['168']['parent']=dict(id='parent',state=dict(type='started'))
        self.api.items['196']['cycle']=dict(id='cycle')
        self.api.items['224']['releases']['nodes']=[dict(id='release')]
        self.api.items['1']['title']='Опубликовать релиз'
        self.tick('2.0.43')
        self.tick('2.0.43')
        self.assertEqual(len(self.api.writes),20)
        self.assertEqual(self.api.writes[0],'252')
        self.assertNotIn('1',self.api.writes)
        self.assertFalse(set(self.api.writes)&{str(i*28) for i in range(9)})
        self.tick('2.0.44')
        self.assertEqual(len(set(self.api.writes)),40)

    def test_restart_after_uncertain_write_and_concurrent_edit(self):
        self.send('archive_on')
        def crash(i):
            raise KeyboardInterrupt
        self.api.after=crash
        with self.assertRaises(KeyboardInterrupt):self.tick()
        self.s.db.close()
        self.s=Store(self.path)
        self.api.after=None
        self.api.items['112']['state']['type']='started'
        self.tick()
        self.assertEqual(len(self.api.writes),19)
        self.assertEqual(len(set(self.api.writes)),19)
        self.assertNotIn('112',self.api.writes)

    def test_disable_stops_batch_and_no_repeat_on_unknown_outcome(self):
        self.send('archive_on')
        self.api.after=lambda i:self.send('archive_off')
        self.tick()
        self.tick()
        self.assertEqual(len(self.api.writes),1)
        self.send('archive_on')
        def timeout(i):
            i['archivedAt']=None
            raise TimeoutError
        self.api=Api(250)
        self.api.after=timeout
        self.tick('2.0.43')
        self.tick('2.0.43')
        self.tick('2.0.43')
        self.assertEqual(len(self.api.writes),1)
        self.assertIn('не подтверждена',ar.view(self.s)['info'])

    def test_release_lock_and_catch_up_after_restart(self):
        self.send('archive_on')
        self.s.set_meta('bundle_release_lock','2.0.42')
        self.tick()
        self.api.preflight.assert_not_called()
        self.s.set_meta('bundle_release_lock','')
        for v in ('2.0.43','2.0.42'):
            self.s.set_meta('telegram_release:'+v,json.dumps(dict(plan=dict(version=v),status='complete',
                            receipts=dict(publish=True,parity=True))))
        self.tick('2.0.43')
        self.assertEqual(ar.setting(self.s)['seen'],'2.0.42')
        self.tick('2.0.43')
        self.assertEqual(ar.setting(self.s)['seen'],'2.0.43')
        self.assertEqual(self.api.preflight.call_count,2)
        self.assertEqual(len(self.api.writes),20)

    def test_permission_denial_and_short_batch(self):
        self.send('archive_on')
        self.api.preflight.side_effect=PermissionError
        self.tick()
        self.assertIn('доступ',ar.view(self.s)['info'])
        self.assertFalse(self.api.writes)
        self.api.preflight.side_effect=None
        for i in list(self.api.items.values())[2:]:
            i['state']['type']='started'
        self.tick('2.0.43')
        self.assertEqual(self.api.writes,['0','1'])
        self.assertIn('Перенесено в архив — 2',ar.view(self.s)['info'])

    def test_linked_open_or_blocking_issues_excluded(self):
        i=issue(123)
        i['parent']=dict(id='closed',state=dict(type='completed'))
        link=dict(type='related',relatedIssue=dict(state=dict(type='completed')))
        i['relations']['nodes']=[link]
        self.assertTrue(ar.eligible(i,1800000000))
        link['type']='blocks'
        self.assertFalse(ar.eligible(i,1800000000))
        link['type']='related'
        link['relatedIssue']['state']['type']='backlog'
        self.assertFalse(ar.eligible(i,1800000000))
