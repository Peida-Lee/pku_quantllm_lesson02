"""Lecture slide 34: equal evaluation budgets; fixed, harness, trained surrogate."""
import os
for name in ('OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS','ARROW_NUM_THREADS'):
    os.environ[name]='1'
import gc
import itertools
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import psutil
from sklearn.linear_model import Ridge, LogisticRegression
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from runtime import ROOT, now, save, digest, reserve_performance_cores
from evolution import FACTORS, canonical, key
from experiment import load_market, View, Evaluator, base_config, DEVELOPMENT, HISTORICAL, SCENARIOS, simulate

PRIOR=ROOT/'run_20261103_025400'
ARMS={'fixed_baseline':'random','feedback_harness':'evolution','trained_surrogate':'training'}


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def quality_reasons(record):
    if record.get('status')!='complete':
        return ['evaluation_error']
    if set(record['periods'])!=set(DEVELOPMENT):
        raise ValueError('Only development periods may enter selection or model training')
    reasons=[]
    for period,value in record['periods'].items():
        info=value['rank_ic'];execution=value['execution']
        if info['n']<20 or info['mean'] is None or info['mean']<=0:
            reasons.append(period+':nonpositive_or_insufficient_IC')
        if execution['terminal']['writeoff_loss']>0:
            reasons.append(period+':writeoff')
        if execution['terminal']['residual_value']>.01*execution['metrics']['final_nav']:
            reasons.append(period+':residual_above_1pct')
    return reasons


def choose_qualified(records):
    pool=[r for r in records if not quality_reasons(r)]
    return max(pool,key=lambda r:(r['fitness'],r['id'])) if pool else None


def features(weights):
    w=np.array(weights,dtype=float);w/=w.sum()
    return np.r_[w,w*w,[w[i]*w[j] for i in range(8) for j in range(i+1,8)],np.count_nonzero(w)/3.]


def candidate_bank():
    bank=set()
    for count in (2,3):
        for positions in itertools.combinations(range(8),count):
            for amounts in itertools.product(range(1,5),repeat=count):
                weights=[0]*8
                for position,amount in zip(positions,amounts):weights[position]=amount
                bank.add(canonical(weights))
    return sorted(bank)


def fit_surrogate(records, bank):
    # Models can consume only the initial seed and their OWN earlier results.
    if any(r['arm'] not in ('shared_seed','training') for r in records):
        raise ValueError('The training arm cannot read baseline/harness outcomes')
    usable=[r for r in records if r['status']=='complete']
    for record in usable:quality_reasons(record)
    x=np.stack([features(r['weights']) for r in usable])
    y=np.array([r['fitness'] for r in usable])
    q=np.array([int(not quality_reasons(r)) for r in usable])
    scaler=StandardScaler().fit(x)
    z=scaler.transform(x);target=scaler.transform(np.stack([features(w) for w in bank]))
    ridge=Ridge(alpha=1.).fit(z,y)
    predicted=np.clip(ridge.predict(target),-5.,5.)
    classifier=None
    if len(np.unique(q))==2:
        classifier=LogisticRegression(C=1.,l1_ratio=0.,max_iter=1000,random_state=20261103).fit(z,q)
        probability=classifier.predict_proba(target)[:,1]
    else:
        probability=np.full(len(bank),(int(q.sum())+1)/(len(q)+2))
    plain=np.stack([np.array(w,dtype=float)/sum(w) for w in bank])
    known=np.stack([np.array(r['weights'],dtype=float)/sum(r['weights']) for r in usable])
    novelty=np.sqrt(((plain[:,None,:]-known[None,:,:])**2).sum(axis=2)).min(axis=1)
    acquisition=predicted-.5*(1-probability)+.1*novelty
    state={'training_ids':[r['id'] for r in usable],'training_rows':len(usable),
           'feature_dimension':int(x.shape[1]),'positive_quality_labels':int(q.sum()),
           'scaler_mean':scaler.mean_.tolist(),'scaler_scale':scaler.scale_.tolist(),
           'ridge_coef':ridge.coef_.tolist(),'ridge_intercept':ridge.intercept_,
           'logistic_coef':classifier.coef_.tolist() if classifier is not None else None,
           'logistic_intercept':classifier.intercept_.tolist() if classifier is not None else None,
           'ridge_fits':1,'logistic_fits':int(classifier is not None),
           'objective':'predicted_fitness - 0.5*(1-p_quality) + 0.1*nearest_weight_distance'}
    return acquisition,predicted,probability,state


def run():
    affinity=reserve_performance_cores();started=time.monotonic()
    stamp=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d_%H%M%S')
    output=ROOT/('class34_'+stamp);output.mkdir()
    prior_protocol=read(PRIOR/'protocol.json')
    # A single code-identity check establishes that the two cached arms use the
    # exact evaluator reused here; this is not a repeat file-transfer audit.
    current={name:digest(ROOT/name) for name in prior_protocol['code_sha256']}
    if current!=prior_protocol['code_sha256']:
        raise RuntimeError('Cached arms do not match the current shared evaluator')
    old_records=read(PRIOR/'candidates.json')
    seeds=[r for r in old_records if r['arm']=='shared_seed']
    bank=candidate_bank();bank_features_count=len(bank)
    protocol={**prior_protocol,'frozen_at':now(),'extension':'lecture_slide34_equal_evaluation_budget',
              'teacher_attachment_status':'downloaded_and_all_48_slides_read',
              'teacher_source':'sources/PKU_LLM_Evolution_20261030.1.pptx; slide 34',
              'comparison_arms':ARMS,'new_candidates_per_arm':24,'shared_seed_evaluations':8,
              'source_of_cached_arms':PRIOR.name,'cached_arm_status':'exact shared evaluator; existing scores reused',
              'trained_model':'45-feature StandardScaler + Ridge(alpha=1) + LogisticRegression(C=1); candidate fitness/quality surrogate',
              'external_LLM_calls':0,'LLM_parameter_training':False,'training_scope':'small candidate evaluation surrogate',
              'candidate_bank_size':bank_features_count,'generation_proposal':'3 acquisition leaders + 3 fixed-seed exploratory draws',
              'common_final_selection':'both development IC means>0, >=20 IC days, zero writeoff, residual<=1% NAV; highest fitness among eligible seeds/new candidates',
              'selection_revision_reason':'Apply the same absolute gate to initial benchmarks and new candidates. An ineligible incumbent may be displayed only as a reference.',
              'budget_definition':'24 new candidates x 2 development accounts per arm; 8 seed evaluations shared; surrogate fitting cost recorded separately',
              'cost_comparison_limit':'the two cached arms ran earlier; wall time is disclosed, not used as a matched hardware speed comparison',
              'new_code_sha256':{'class34_comparison.py':digest(ROOT/'class34_comparison.py')},'resource_policy':affinity,
              'available_memory_gib':psutil.virtual_memory().available/2**30}
    save(output/'protocol.json',protocol)
    def progress(message,**details):
        value={'at':now(),'elapsed_seconds':time.monotonic()-started,'message':message,**details}
        save(output/'progress.json',value);print(json.dumps(value,ensure_ascii=False),flush=True)
    progress('loading_development_prefix')
    market=load_market(Path(prior_protocol['source']['path']),'2024-12-31')
    view=View(market)
    for period in DEVELOPMENT.values():market.eligible(base_config(*period))
    evaluator=Evaluator(view,output);own=list(seeds);new=[];seen={key(r['weights']) for r in seeds}
    rng=np.random.default_rng(306112026);training_cpu=training_wall=0.;fit_counts={'ridge':0,'logistic':0}
    for generation in range(1,5):
        available=[w for w in bank if key(w) not in seen]
        tick=time.monotonic();cpu=time.process_time()
        acquisition,predicted,probability,state=fit_surrogate(own,available)
        training_wall+=time.monotonic()-tick;training_cpu+=time.process_time()-cpu
        fit_counts['ridge']+=state['ridge_fits'];fit_counts['logistic']+=state['logistic_fits']
        ranked=np.argsort(-acquisition,kind='stable').tolist();chosen=ranked[:3]
        remainder=[i for i in range(len(available)) if i not in chosen]
        chosen+=list(map(int,rng.choice(remainder,size=3,replace=False)))
        proposals=[]
        for j,index in enumerate(chosen):
            weights=available[index];seen.add(key(weights))
            proposals.append({'id':f'training_g{generation:02d}_{j:02d}','arm':'training','generation':generation,
                              'weights':weights,'parents':[],'operator':'surrogate_acquisition' if j<3 else 'fixed_seed_exploration',
                              'model_checkpoint':f'generation_{generation:02d}','model_training_ids':state['training_ids'],
                              'predicted_fitness_before_evaluation':float(predicted[index]),
                              'predicted_quality_before_evaluation':float(probability[index])})
        save(output/'models'/f'generation_{generation:02d}.json',state)
        save(output/'proposals'/f'generation_{generation:02d}.json',proposals)
        progress('training_arm_evaluation',generation=generation,model_training_rows=state['training_rows'])
        batch=evaluator.batch(proposals,4)
        new.extend(batch);own.extend(batch)
        save(output/'training_candidates.json',new)
    records=old_records+new
    selections={};summary=[]
    for name,arm in ARMS.items():
        rows=seeds+[r for r in records if r['arm']==arm]
        chosen=choose_qualified(rows)
        if chosen is not None:selections[name]={k:chosen[k] for k in ('id','weights','formula')}
        arm_rows=[r for r in records if r['arm']==arm]
        summary.append({'arm':name,'source_arm':arm,'new_candidates':len(arm_rows),
                        'complete':sum(r['status']=='complete' for r in arm_rows),
                        'engineering_completion_rate':sum(r['status']=='complete' for r in arm_rows)/len(arm_rows),
                        'absolute_quality_passes':sum(not quality_reasons(r) for r in arm_rows),
                        'candidate_elapsed_seconds_sum':sum(r.get('elapsed_seconds',0.) for r in arm_rows),
                        'selected_id':chosen['id'] if chosen else None,'selected_fitness':chosen['fitness'] if chosen else None,
                        'model_fit_cpu_seconds':training_cpu if arm=='training' else 0.,
                        'model_fit_wall_seconds':training_wall if arm=='training' else 0.,
                        'model_fit_counts':fit_counts if arm=='training' else {},'external_LLM_calls':0})
    frozen={'frozen_at':now(),'selection_uses_only':list(DEVELOPMENT),
            'development_last_exposed_date':str(market.dates[-1].date()),'selected':selections,
            'common_gate':protocol['common_final_selection'],'summary':summary}
    save(output/'selection_freeze.json',frozen);save(output/'candidates.json',records)
    save(output/'comparison_summary.json',summary)
    save(output/'search_runtime.json',{'max_active_evaluations':evaluator.max_active,
                                      'affinity':psutil.Process().cpu_affinity(),'model_fit_counts':fit_counts,
                                      'model_fit_cpu_seconds':training_cpu,'model_fit_wall_seconds':training_wall})
    del evaluator,view,market;gc.collect()
    progress('common_selection_frozen',selected={k:v['id'] for k,v in selections.items()})
    full=load_market(Path(prior_protocol['source']['path']));full_view=View(full)
    unique={}
    for role,spec in selections.items():unique.setdefault(key(spec['weights']),{'spec':spec,'roles':[]})['roles'].append(role)
    finals=[];failures=[]
    for value in unique.values():
        spec=value['spec'];score=full_view.score(spec['weights'])
        for period_name,period in HISTORICAL.items():
            ic,daily_ic=full_view.information(score,period)
            for scenario,(multiplier,capacity) in SCENARIOS.items():
                folder=output/'historical'/spec['id']/period_name/scenario;folder.mkdir(parents=True)
                try:
                    config=base_config(*period,max_participation=capacity,max_daily_participation=capacity)
                    sim=simulate(full,score,config,cost_multiplier=multiplier,keep_trades=True)
                    for field in ('daily','trades','orders','holdings'):sim[field].to_csv(folder/(field+'.csv.gz'),index=False,compression='gzip')
                    daily_ic.to_csv(folder/'rank_ic.csv',index=False)
                    from dataclasses import asdict
                    item={'id':spec['id'],'roles':value['roles'],'weights':spec['weights'],'formula':spec['formula'],
                          'period':period_name,'scenario':scenario,'rank_ic':ic,'config':asdict(config),
                          'cost_multiplier':multiplier,**{k:v for k,v in sim.items() if k not in ('daily','trades','orders','holdings')},
                          'directory':str(folder.relative_to(output))}
                    save(folder/'summary.json',item);finals.append(item)
                    progress('historical_complete',id=spec['id'],period=period_name,scenario=scenario)
                except Exception as error:
                    failure={'id':spec['id'],'period':period_name,'scenario':scenario,'error':str(error)}
                    failures.append(failure);save(folder/'error.json',failure)
    result={'status':'computed_pending_validation','finished_at':now(),'run':output.name,
            'source_dates':len(full.dates),'symbols':len(full.symbols),'last_source_date':str(full.dates[-1].date()),
            'selection_freeze':frozen,'candidate_count':len(records),
            'candidate_failures':[r['id'] for r in records if r['status']!='complete'],
            'historical_scenarios':finals,'historical_failures':failures,'elapsed_seconds':time.monotonic()-started}
    save(output/'result.json',result);save(ROOT/'latest_class34.json',{'run':output.name})
    progress('class34_complete',candidate_count=len(records),historical_scenarios=len(finals),failures=len(failures))
    print('OUTPUT='+str(output),flush=True)


if __name__=='__main__':
    with threadpool_limits(limits=1):run()
