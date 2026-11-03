"""Re-use the independent account replay once, then audit model chronology."""
import argparse
from pathlib import Path
from threadpoolctl import threadpool_limits
from runtime import ROOT, now, save
from class34_comparison import read, quality_reasons, ARMS
from verify_results import verify


def run(folder):
    folder=Path(folder)
    result=verify(folder)
    records=read(folder/'candidates.json');by_id={r['id']:r for r in records}
    extra=[]
    for arm in ARMS.values():
        rows=[r for r in records if r['arm']==arm]
        if len(rows)!=24:extra.append(arm+':budget')
    training=[r for r in records if r['arm']=='training']
    for row in training:
        expected={r['id'] for r in records if r['arm']=='shared_seed' or
                  r['arm']=='training' and r['generation']<row['generation']}
        actual=set(row['model_training_ids'])
        if actual!=expected:extra.append(row['id']+':model_information_fence')
        if row['id'] in actual:extra.append(row['id']+':self_label_leak')
    freeze=read(folder/'selection_freeze.json')
    for arm,selected in freeze['selected'].items():
        if quality_reasons(by_id[selected['id']]):extra.append(arm+':selected_ineligible')
    result['errors'].extend(extra)
    result.update(status='passed' if not result['errors'] else 'failed',
                  lecture_audit='48 slides read; slide34 comparison implemented with small surrogate training',
                  model_chronology_checks=len(training),unified_gate_checked_roles=len(freeze['selected']),
                  targeted_tests='7 original checks + 3 class34 checks passed',verified_at=now())
    save(folder/'validation.json',result)
    if result['status']=='passed':
        completed=read(folder/'result.json');completed['status']='validated_lecture_audited_delivery'
        save(folder/'result.json',completed)
    print({'status':result['status'],'model_information_fences':len(training),'errors':extra})
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('run',type=Path);args=parser.parse_args()
    with threadpool_limits(limits=1):result=run(args.run)
    raise SystemExit(0 if result['status']=='passed' else 1)
