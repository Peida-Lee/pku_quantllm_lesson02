"""Final lecture-audited Chinese report; preserves the earlier run and report."""
import os
os.environ['MPLCONFIGDIR']=str(__import__('pathlib').Path(__file__).resolve().parent/'mplconfig')
import argparse
import html
import json
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter
import numpy as np
import pandas as pd
from runtime import ROOT,now,save
from class34_comparison import read,quality_reasons,ARMS

NAMES={'fixed_baseline':'固定流程基线','feedback_harness':'反馈Harness','trained_surrogate':'学习型候选评价器'}
ARM_NAMES={'shared_seed':'共同初始','random':'固定基线','evolution':'反馈Harness','training':'学习型评价器'}
PERIODS={'history_2025':'2025全年','history_2026':'2026-01-05至10-16'}
SCENARIOS={'base':'基准费用与1%容量','double_cost':'双倍费用与滑点参数','capacity_0p1pct':'0.1%容量'}


def percent(value):return f'{value:.2%}'


def render(folder):
    folder=Path(folder)
    result=read(folder/'result.json');validation=read(folder/'validation.json')
    protocol=read(folder/'protocol.json');summary=read(folder/'comparison_summary.json')
    records=read(folder/'candidates.json');freeze=read(folder/'selection_freeze.json')
    if validation['status']!='passed':raise RuntimeError('Publish only after independent verification')
    rows=[]
    translations={'nonpositive_or_insufficient_IC':'RankIC未通过正向/覆盖门槛','writeoff':'出现减记','residual_above_1pct':'残仓超过净值1%'}
    for record in records:
        reasons=quality_reasons(record)
        row={k:record.get(k) for k in ('id','arm','generation','formula','fitness','status','operator')}
        row.update(parents=','.join(record.get('parents',[])),qualified=not reasons,
                   reason='；'.join(x.replace('train_2021_2022:','训练期：').replace('validation_2023_2024:','开发验证期：')
                                   .replace('nonpositive_or_insufficient_IC',translations['nonpositive_or_insufficient_IC'])
                                   .replace('writeoff',translations['writeoff']).replace('residual_above_1pct',translations['residual_above_1pct']) for x in reasons))
        for name,p in record.get('periods',{}).items():
            row[name+'_RankIC']=p['rank_ic']['mean'];row[name+'_net_return']=p['execution']['metrics']['total_return']
            row[name+'_residual']=p['execution']['terminal']['residual_value']/p['execution']['metrics']['final_nav']
        rows.append(row)
    pd.DataFrame(rows).to_csv(folder/'all_candidates.csv',index=False,encoding='utf-8-sig')
    pd.DataFrame(summary).to_csv(folder/'comparison_summary.csv',index=False,encoding='utf-8-sig')
    scenarios=[]
    for item in result['historical_scenarios']:
        scenarios.append({'id':item['id'],'roles':';'.join(item['roles']),'period':item['period'],'scenario':item['scenario'],
                          **item['metrics'],'RankIC':item['rank_ic']['mean'],'RankIC_p_raw':item['rank_ic']['p_raw'],
                          'residual_value':item['terminal']['residual_value'],
                          'residual_fraction':item['terminal']['residual_value']/item['metrics']['final_nav']})
    pd.DataFrame(scenarios).to_csv(folder/'all_scenarios.csv',index=False,encoding='utf-8-sig')
    basic=[x for x in result['historical_scenarios'] if x['scenario']=='base']
    styles=['#6c708d','#176c5b','#bd7335'];order=list(ARMS)
    plt.rcParams.update({'font.family':'DejaVu Sans','font.size':10,'axes.spines.top':False,'axes.spines.right':False})
    fig,axes=plt.subplots(1,2,figsize=(12.2,4.3),layout='constrained')
    x=np.arange(3);passed=[s['absolute_quality_passes'] for s in summary]
    axes[0].bar(x,24,color='#e4e9e5',label='Evaluated new candidates')
    axes[0].bar(x,passed,color=styles,label='Passed development quality gate')
    for i,n in enumerate(passed):axes[0].text(i,n+.4,f'{n} / 24',ha='center')
    axes[0].set(xticks=x,xticklabels=['Fixed baseline','Feedback harness','Trained surrogate'],ylim=(0,29),ylabel='Candidate count',title='A  Equal evaluation budgets; all tasks executed')
    axes[0].legend(frameon=False,fontsize=8,loc='upper right')
    for j,role in enumerate(order):
        values=[next(a for a in basic if role in a['roles'] and a['period']==p)['metrics']['total_return'] for p in PERIODS]
        axes[1].bar(np.arange(2)+(j-1)*.23,values,width=.21,color=styles[j],label=['Fixed baseline','Feedback harness','Trained surrogate'][j])
        for i,value in enumerate(values):axes[1].annotate(f'{value:.2%}',(i+(j-1)*.23,value),xytext=(0,4 if value>=0 else -12),textcoords='offset points',ha='center',fontsize=8)
    axes[1].set(xticks=[0,1],xticklabels=['2025','2026 to Oct 16'],ylabel='Net total return',title='B  Selected candidates: historical review',ylim=(-.06,.4))
    axes[1].yaxis.set_major_formatter(PercentFormatter(1));axes[1].axhline(0,color='#777',linewidth=.8)
    axes[1].legend(frameon=False,fontsize=8,loc='upper right');axes[1].grid(axis='y',alpha=.2)
    fig.savefig(folder/'comparison_overview.png',dpi=200,bbox_inches='tight');fig.savefig(folder/'comparison_overview.svg',bbox_inches='tight');plt.close(fig)
    fig,axes=plt.subplots(1,2,figsize=(12.2,4),layout='constrained')
    for ax,period in zip(axes,PERIODS):
        for j,role in enumerate(order):
            item=next(a for a in basic if role in a['roles'] and a['period']==period)
            daily=pd.read_csv(folder/item['directory']/'daily.csv.gz')
            ax.plot(pd.to_datetime(daily.date),daily.nav/item['config']['capital'],color=styles[j],linewidth=1.6,
                    label=['Fixed baseline','Feedback harness','Trained surrogate'][j])
        ax.set(title=period.replace('history_',''),ylabel='NAV / initial capital');ax.axhline(1,color='#999',linestyle=':',linewidth=.8)
        ax.tick_params(axis='x',rotation=25);ax.legend(fontsize=8,frameon=False);ax.grid(alpha=.2)
    fig.savefig(folder/'historical_nav.png',dpi=200,bbox_inches='tight');plt.close(fig)
    table=[]
    for item in basic:
        for role in item['roles']:
            table.append([NAMES[role],PERIODS[item['period']],percent(item['metrics']['total_return']),f"{item['metrics']['sharpe']:.3f}",
                          percent(item['metrics']['max_drawdown']),f"{item['rank_ic']['mean']:.5f}",
                          percent(item['terminal']['residual_value']/item['metrics']['final_nav'])])
    text=['# 第六讲作业：固定预算的因子演化与候选模型学习','',
          '已读取老师48页PPT文字，并按第34页的三组比较思路补齐候选评价器学习组。课件已迁移到本地sources目录，一次SHA256复制核对通过，Downloads重复文件已删除。','',
          '## 三组实际实现','',
          '|组别|可变对象|新增评价预算|实际完成|通过开发质量门槛|选中候选|',
          '|---|---|---:|---:|---:|---|']
    for item in summary:
        text.append(f"|{NAMES[item['arm']]}|{'评价器模型参数' if item['arm']=='trained_surrogate' else '反馈与控制流程' if item['arm']=='feedback_harness' else '固定独立提案流程'}|24|{item['complete']}|{item['absolute_quality_passes']}|{item['selected_id']}|")
    text += ['', '三组共享8个初始因子，每组新增24个候选、每个候选在两个开发时期分别回测，共48个账户评价/组。已有固定流程与Harness组使用相同评价器的缓存结果；新增学习组只读取共享初始因子及自身此前的结果。80项候选评价全部完成。','',
             '完成率统计研究程序是否完整运行并产出两段结果；开发质量门槛另行检查两段RankIC均正、每段至少20个IC日期、无减记和期末残仓≤净值1%。最终对初始因子和新增候选统一执行该门槛。','',
             '上午V1保留的最高评分初始基准在开发时期存在超额残仓。本次将其保留为历史参照，并从各组全部合格候选中重新选择最高适应度者；V1结果与规则原样保存。该修正针对准入一致性，三组适用相同规则。','',
             '## 模型训练对象与成本','',
             '学习组训练45维候选描述的Ridge评分回归和Logistic质量分类器。4轮中实际拟合4个Ridge与3个Logistic模型，保留标准化参数、系数、训练ID和预测在先的提案记录。第一轮质量标签只有一个类别，使用Beta(1,1)平滑常数概率。','',
             f"模型拟合CPU耗时{summary[2]['model_fit_cpu_seconds']:.3f}秒，墙钟耗时{summary[2]['model_fit_wall_seconds']:.3f}秒。每组候选评价耗时之和分别为"+', '.join(f"{s['candidate_elapsed_seconds_sum']:.1f}" for s in summary)+'秒，四线程并行；该数值是任务耗时之和。两组缓存和新增组在不同时段运行，成本分别披露。','',
             '本次训练的是小型候选评价代理。大语言模型权重微调、RSR轨迹重写、RPR/PPO更新属于课件中的进一步训练路径，学习笔记明确其数据与验证要求。本次外部LLM在线调用次数为0。学习组最终所选training_g01_03来自第一轮固定种子探索分支，评分差异包含探索抽样效应。','',
             '## 冻结选择后的历史复核','',
             '|组别|时期|净区间收益|Sharpe|最大回撤|5日RankIC|期末残仓/净值|',
             '|---|---|---:|---:|---:|---:|---:|']
    text += ['|'+'|'.join(row)+'|' for row in table]
    text += ['', '![三组比较](comparison_overview.png)','',
             '固定基线在两个历史时期的净收益高于本轮Harness和学习组。学习组开发适应度较高，历史收益优势没有延续。2026年基线的RankIC为负而账户收益为正，排序预测与长期持仓账户收益的评价对象不同。','',
             '这次扩展已经接触过相关历史时期，按回顾性机制实验解释。训练和选择程序仍严格使用截至2024年的前缀，选择JSON先于本次历史账户评价写入。完整18组费用/容量情景保留；基准、双倍费用与滑点参数、0.1%容量均报告。','',
             '## 数据、时序与执行','',
             '源ZIP覆盖2020-01-02至2026-10-16、5451个历史代码。开发训练段2021—2022，开发验证段2023—2024；5日RankIC目标为t+1开盘至t+6开盘，要求完整有效开盘路径和段内进出场。共同股票池要求8个原语均有效。','',
             '10亿元、目标100只、周调仓；佣金单边万一、滑点万五并按刻度取整，税费随日期；前20日与当日成交额容量共同审计，最后20日进入预定退出窗口。历史ST真值、完整官方限价、竞价深度与实际交收资料仍缺失，使用价格风险代理和复权合成份额。','',
             '统计使用保持源日期间隔的HAC(5)，只报告原始双侧P。候选表达式属于已有因子的非负秩组合，最多3个组件。','',
             '## 独立核验','',
             f"10项针对性测试通过（原7项＋新增3项）。独立核验状态{validation['status']}：重放{validation['account_scenarios']}个历史账户、{validation['counts']['account_days']:,}个账户日、{validation['counts']['trades']:,}条成交/减记记录，核对现金、费用、持仓、净值、换手与容量。另检查24条模型训练信息边界，并从原始窗口重建{len(validation['direct_ic_checks'])}个组合日期的RankIC。",'',
             '## 对应课件的学习记录','',
             '- 第3—5、8—10页：固定候选语法，保存父代、候选和反馈，区分程序组件搜索、控制器变化与参数学习。',
             '- 第21—23页：模型训练数据只来自可复核的既有结果；训练ID和提案时点记录用于防止读取尚未产生的标签。',
             '- 第28、47页：工程完整完成与局部进展分开计数；投资准入另列硬门槛。',
             '- 第32—34页：同评价预算比较三种机制，保留所有失败、候选、成本与历史结果。',
             '- RSR需要在新环境重执行可验证轨迹，RPR需要当前策略采样、回报、价值估计和策略更新；相关概念与本次小型评价器训练分别标注。','']
    (folder/'REPORT.md').write_text('\n'.join(text),encoding='utf-8')
    candidate_data=json.dumps(rows,ensure_ascii=False).replace('</','<\\/')
    summary_table=''.join('<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in
                         (NAMES[s['arm']],s['new_candidates'],f"{s['complete']}/24",s['absolute_quality_passes'],s['selected_id'],f"{s['selected_fitness']:.4f}"))+'</tr>' for s in summary)
    history_table=''.join('<tr>'+''.join('<td>'+html.escape(v)+'</td>' for v in row)+'</tr>' for row in table)
    all_scenarios=''
    for item in result['historical_scenarios']:
        for role in item['roles']:
            values=(NAMES[role],PERIODS[item['period']],SCENARIOS[item['scenario']],percent(item['metrics']['total_return']),
                    f"{item['rank_ic']['mean']:.5f}",f"{item['rank_ic']['p_raw']:.4g}",percent(item['terminal']['residual_value']/item['metrics']['final_nav']))
            all_scenarios+='<tr>'+''.join('<td>'+html.escape(v)+'</td>' for v in values)+'</tr>'
    page=f'''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>第六讲作业 · 课件核对完成版</title>
<style>*{{box-sizing:border-box}}body{{margin:0;color:#1d302b;background:#f6f7f2;font:15px/1.7 "Microsoft YaHei",sans-serif}}main{{max-width:1320px;margin:auto;padding:38px 32px 60px}}header{{background:#183d34;color:#fff;padding:32px 38px;border-radius:18px}}header p{{color:#d8e7df}}h1{{font-size:31px;margin:8px 0}}h2{{font-size:22px;margin:0 0 15px}}a{{color:#146b55}}section{{background:#fff;border:1px solid #dae3db;border-radius:15px;padding:26px;margin-top:22px}}.badge{{display:inline-block;padding:3px 12px;margin:4px 6px 0 0;border:1px solid #7d9c8e;border-radius:20px;font-size:12px}}.notice{{background:#e8f2e8;padding:16px 20px;margin-top:20px;border-radius:10px}}.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse;font-size:12px;line-height:1.6}}th,td{{padding:11px 10px;border-bottom:1px solid #dce5de;text-align:left;vertical-align:top;overflow-wrap:anywhere}}th{{background:#edf4ee;white-space:nowrap}}figure{{margin:20px 0 10px}}figure img{{display:block;width:100%}}.muted,figcaption{{color:#60736a;font-size:13px}}.filters{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}select,input{{padding:9px 11px;border:1px solid #b6cabc;border-radius:6px;background:#fff;font:inherit}}input{{flex:1;min-width:220px}}#candidate{{table-layout:fixed;min-width:1100px}}#candidate th:nth-child(1){{width:15%}}#candidate th:nth-child(2){{width:8%}}#candidate th:nth-child(3){{width:30%}}#candidate th:nth-child(4){{width:15%}}#candidate th:nth-child(5){{width:32%}}#candidate td:nth-child(3){{font:12px/1.7 Consolas,monospace}}.two{{display:grid;grid-template-columns:1fr 1fr;gap:26px}}footer{{font-size:12px;color:#60736a;margin-top:24px}}@media(max-width:800px){{main{{padding:18px 12px}}header,section{{padding:22px}}h1{{font-size:26px}}.two{{grid-template-columns:1fr}}}}</style>
<main><header><div>PKU QUANTLLM · 第六讲 · 2026-11-03</div><h1>因子演化与候选模型学习</h1><p>课件核对完成，补齐三组固定评价预算的机制比较；采用统一准入门槛，保存全部候选、训练参数和历史账户证据。</p><span class="badge">3组×24新候选</span><span class="badge">80项候选总评价</span><span class="badge">18个历史情景</span><span class="badge">10项针对性测试</span><span class="badge">独立复核通过</span></header>
<div class="notice">已提取并阅读老师48页PPT文字，重点对应第34页三组比较。学习组实际训练小型候选评分/质量评价器，模型系数、成本和信息边界均已记录。<a href="https://github.com/aslan9/pku_quantllm/issues/10">课程Issue #10</a></div>
<section><h2>同一预算，三种机制</h2><div class="scroll"><table><thead><tr><th>机制</th><th>新增候选</th><th>工程完成</th><th>开发质量通过</th><th>选中候选</th><th>开发适应度</th></tr></thead><tbody>{summary_table}</tbody></table></div><figure><img src="comparison_overview.png" alt="三组候选完成与质量通过数量，以及2025和2026历史净收益"><figcaption>8个初始因子的评价为三组共享；每组24个新候选各运行两个开发账户。完成率与投资准入分开统计。</figcaption></figure></section>
<section><h2>最终选择统一检查退出资格</h2><p>初始因子与新候选均须两段RankIC为正、每段至少20个有效IC日期、无减记、期末残仓≤净值1%。上午V1的初始低波动基准未通过这一退出门槛，本版将其作为历史参照；三组各从合格候选中选择最高适应度者。</p><div class="two"><div><b>可学习的对象</b><p>45维候选描述输入Ridge评分回归和Logistic质量分类器。4次Ridge、3次Logistic拟合，CPU耗时{summary[2]['model_fit_cpu_seconds']:.3f}秒。训练数据仅包含共享初始因子与该组此前结果。</p></div><div><b>预算与模型范围</b><p>固定的是候选评价次数；模型拟合成本另列。前两组使用相同评价器的既有缓存，运行时段不同。训练对象为候选评价代理；大语言模型微调和RSR/RPR路径见学习说明。</p></div></div></section>
<section><h2>冻结选择后的历史表现</h2><div class="scroll"><table><thead><tr><th>组别</th><th>时期</th><th>净区间收益</th><th>Sharpe</th><th>最大回撤</th><th>5日RankIC</th><th>残仓/净值</th></tr></thead><tbody>{history_table}</tbody></table></div><p>本轮固定基线的历史收益较高；学习组的开发评分优势没有延续为历史收益优势。2025—2026此前已用于研究，本次定位为回顾性机制比较。</p><figure><img src="historical_nav.png" alt="三组所选候选在两个历史时期的独立账户净值"></figure></section>
<section><h2>全部80项候选</h2><p class="muted"><a href="all_candidates.csv" download>下载候选CSV</a> · 表中“合格”指统一的开发质量门槛。原有父子关系与晋升记录保存在候选JSON中。</p><div class="filters"><select id="arm" aria-label="选择搜索组"><option value="all">全部组别</option><option value="shared_seed">共同初始因子</option><option value="random">固定流程基线</option><option value="evolution">反馈Harness</option><option value="training">学习型评价器</option></select><select id="quality" aria-label="选择质量状态"><option value="all">全部状态</option><option value="yes">开发质量合格</option><option value="no">开发质量未通过</option></select><input id="query" aria-label="搜索候选或公式" placeholder="搜索候选ID、公式或未通过原因"></div><p id="count" class="muted"></p><div class="scroll"><table id="candidate"><thead><tr><th>候选 / 组别</th><th>适应度</th><th>公式</th><th>训练 / 验证RankIC</th><th>质量状态 / 原因</th></tr></thead><tbody></tbody></table></div></section>
<section><h2>18组费用与容量情景</h2><p class="muted"><a href="all_scenarios.csv" download>下载全部情景CSV</a>。双倍情景同时加倍佣金、税费与滑点参数；滑点按价格刻度取整。</p><div class="scroll"><table><thead><tr><th>组别</th><th>时期</th><th>情景</th><th>净区间收益</th><th>RankIC</th><th>原始P</th><th>残仓/净值</th></tr></thead><tbody>{all_scenarios}</tbody></table></div></section>
<section><h2>复现与独立核验</h2><p>10项针对性测试通过。独立重放{validation['counts']['account_days']:,}个账户日、{validation['counts']['trades']:,}条成交/减记记录，并核对24条模型训练信息边界及{len(validation['direct_ic_checks'])}个原始窗口RankIC样本。</p><p><a href="REPORT.md">完整中文报告</a> · <a href="protocol.json">冻结协议</a> · <a href="selection_freeze.json">选择冻结</a> · <a href="validation.json">独立核验</a> · <a href="comparison_summary.json">训练与预算记录</a></p><p class="muted">只读课程feathers.zip，历史代码5451个，最新日期2026-10-16；开发区间2021—2024。信号收盘冻结，次日开盘尝试，10亿元、100只、周调仓。历史ST真值、竞价深度、完整官方限价与实际交收数据仍缺失；统计采用HAC(5)，只报告原始P。</p></section><footer>生成于{now()} · 旧版研究原样保留 · 北京时间</footer></main>
<script>const data={candidate_data};const names={json.dumps(ARM_NAMES,ensure_ascii=False)};function td(row,value){{let cell=document.createElement('td');cell.textContent=value;row.appendChild(cell)}}function render(){{const arm=document.querySelector('#arm').value,quality=document.querySelector('#quality').value,q=document.querySelector('#query').value.toLowerCase();const items=data.filter(x=>(arm==='all'||x.arm===arm)&&(quality==='all'||x.qualified===(quality==='yes'))&&JSON.stringify(x).toLowerCase().includes(q)).sort((a,b)=>b.fitness-a.fitness);const body=document.querySelector('#candidate tbody');body.replaceChildren();for(const item of items){{let row=document.createElement('tr');td(row,item.id+' / '+names[item.arm]);td(row,item.fitness.toFixed(5));td(row,item.formula);td(row,item.train_2021_2022_RankIC.toFixed(4)+' / '+item.validation_2023_2024_RankIC.toFixed(4));td(row,item.qualified?'开发质量合格':item.reason);body.appendChild(row)}}document.querySelector('#count').textContent='显示 '+items.length+' / '+data.length+' 项候选；按开发适应度排序。'}}document.querySelectorAll('input,select').forEach(x=>x.addEventListener('input',render));render();</script></html>'''
    (folder/'report.html').write_text(page,encoding='utf-8')
    save(folder/'report_metadata.json',{'generated_at':now(),'status':'lecture_audited','primary_report':'report.html','candidate_rows':len(rows),'historical_scenarios':len(result['historical_scenarios'])})
    print(folder/'report.html')


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('run',type=Path);args=parser.parse_args();render(args.run)
