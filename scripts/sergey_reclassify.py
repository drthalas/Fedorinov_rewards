"""Reconcile a confirmed, never-started Mini App task after a classifier fix."""
import argparse
import json
from pathlib import Path
import time

try:
    from .sergey_mini_flow import Store, contract, verify_binding, classify, contract_hash, LABEL_IDS, load, save
    from .sergey_preview import confirmed_mini, row, private_json
    from .sergey_recheck import QUERY
    from .sergey_intake import protected_config, Linear
except ImportError:
    from sergey_mini_flow import Store, contract, verify_binding, classify, contract_hash, LABEL_IDS, load, save
    from sergey_preview import confirmed_mini, row, private_json
    from sergey_recheck import QUERY
    from sergey_intake import protected_config, Linear


def reclassify(s,linear,identifier,prior_hash,backlog):
    rec=s.db.execute('SELECT * FROM preview_queue WHERE identifier=?',(identifier,)).fetchall()
    if len(rec)!=1:raise ValueError('ambiguous_queue_entry')
    r=dict(rec[0])
    key=r['draft_id']
    marker='reclassify:'+key+':'+prior_hash
    if s.meta(marker)=='done':return 'already verified'
    b=json.loads(r['body'])
    if (not confirmed_mini(s,r) or r['contract_hash']!=prior_hash or r['active'] or r['revision']!=1
            or r['stage']!='needs_owner' or b.get('blocker') or b.get('source_head') or b.get('validated')
            or s.meta('mini_railway_only')!='1' or s.meta('owner_preview_only')!='1'):
        raise ValueError('not_an_unstarted_confirmed_task')
    old=json.loads(s.db.execute('SELECT body FROM drafts WHERE id=? AND user_id=?',(key,r['user_id'])).fetchone()[0])
    a=old['analysis']
    tier=max(a['tier'],classify(dict(request=' '.join(a['scope']),answers=old['answers'],mini=True))[0])
    if tier>=old['tier'] or tier!=a['tier'] or tier!='T2':raise ValueError('no_supported_correction')
    new=dict(old,tier=tier,tier_reason=a['tier_reason'])
    payload=contract(new)
    target=dict(r,contract_hash=contract_hash(payload['description']))
    current=linear.call(QUERY,{'id':r['issue_id']})['issue']
    if contract_hash(current['description'])==prior_hash:
        verify_binding(current,r,old,backlog)
        if s.meta(marker):raise ValueError('uncertain_write_check_linear')
        with s.transaction():
            if row(s,key)!=r or s.meta(marker):raise ValueError('queue_changed')
            s.set_meta(marker,'intent')
        linear.call('''mutation($id:String!,$d:String!,$add:String!,$remove:String!){
            issueUpdate(id:$id,input:{description:$d,addedLabelIds:[$add],removedLabelIds:[$remove]}){success}}''',
            dict(id=r['issue_id'],d=payload['description'],add=LABEL_IDS[tier],remove=LABEL_IDS[old['tier']]))
        current=linear.call(QUERY,{'id':r['issue_id']})['issue']
    verify_binding(current,target,new,backlog)
    with s.transaction():
        if row(s,key)!=r:raise ValueError('queue_changed')
        b['classification_history']=[dict(tier=old['tier'],contract_hash=prior_hash,at=time.time())]
        b.update(tier=tier,contract=payload['description'])
        s.save(new)
        state=load(s,r['user_id'])
        if key in state['drafts']:
            state['drafts'][key].update(tier=tier,tier_reason=a['tier_reason'])
            save(s,r['user_id'],state)
        s.db.execute('INSERT OR REPLACE INTO task_cache VALUES(?,?,?,?)',(key,r['user_id'],json.dumps(current),time.time()))
        s.db.execute("UPDATE preview_queue SET stage='queued',contract_hash=?,body=?,updated=? WHERE draft_id=?",
                     (target['contract_hash'],json.dumps(b),time.time(),key))
        s.set_meta(marker,'done')
        s.event('tier_corrected',identifier+' '+old['tier']+' -> '+tier)
    return 'verified '+identifier+' '+tier


if __name__=='__main__':
    args=argparse.ArgumentParser()
    args.add_argument('identifier')
    args.add_argument('contract_hash')
    opts=args.parse_args()
    base=Path(__file__).resolve().parents[1]/'data'
    cfg=protected_config(base/'sergey-intake/credentials.json')
    linear=Linear(cfg['LINEAR_API_KEY'],cfg['LABEL_IDS'])
    preview=private_json(base/'sergey-delivery/owner-preview.json')
    store=Store(base/'sergey-intake/intake.sqlite3')
    try:print(reclassify(store,linear,opts.identifier,opts.contract_hash,preview['linear_states']['queue']))
    finally:store.db.close()
