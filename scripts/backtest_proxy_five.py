"""Research-only single-stat adaptation; not live Fantasy Score V2."""
import hashlib, json
import numpy as np
import pandas as pd
from scipy.special import ndtr
from scripts import backtest_3years as original

def main():
    frames=[original.load_season(s) for s in original.SEASONS]
    hashes=tuple(hashlib.sha256(f.to_csv(index=False).encode()).hexdigest() for f in frames)
    if hashes!=original.EXPECTED_HASHES:
        raise RuntimeError("Original input hashes differ")
    games=pd.concat(frames,ignore_index=True)
    # Preserve original replay, including its original RNG sequence.
    results=original.run(games)
    keys=['season','player','game_id','stat']
    common=results.groupby(keys).variant.nunique().reset_index(name='n')
    paired=results.merge(common[common.n==len(original.VARIANTS)+1][keys],on=keys)
    a=paired[paired.variant=='combined'].copy()
    if a.duplicated(keys).any() or a.groupby('stat').size().to_dict()!=original.EXPECTED_COUNTS:
        raise RuntimeError("Original cohort mismatch")
    m=paired[paired.variant==original.MC_VARIANT].copy()
    a=a.merge(m[keys+['direction','probability','win','line','anchor_source']],on=keys,suffixes=('','_mc'),validate='one_to_one')
    if not (a.line==a.line_mc).all():raise RuntimeError("line mismatch")
    # MC V1 here means original historical market-proxy MC, not live Fantasy MC V1.
    a=a[(a.anchor_source=='rolling15')&(a.anchor_source_mc=='rolling15')].copy()
    histories=[]
    for player,g in games.groupby('PLAYER_ID',sort=False):
        g=g.sort_values(['GAME_DATE','GAME_ID']).reset_index(drop=True)
        dates=g.GAME_DATE.astype('int64').to_numpy()
        vals=g[list(original.STATS)].to_numpy(float)
        for i in range(30,len(g)):
            t=g.iloc[i]
            cutoff=t.GAME_DATE if t.SYNTHETIC_DATE else t.GAME_DATE.normalize()
            j=int(np.searchsorted(dates,cutoff.value if g.GAME_DATE.dtype.unit=='ns' else cutoff.as_unit(g.GAME_DATE.dtype.unit).asm8.astype('int64'),side='left'))
            if j<30:continue
            h=vals[j-30:j]
            for k,stat in enumerate(original.STATS):
                histories.append((t.SEASON,player,t.GAME_ID,stat,h[-15:,k].mean(),h[:,k].mean(),h[:,k].var(ddof=1)))
    h=pd.DataFrame(histories,columns=keys+['anchor','mu','var'])
    a=a.merge(h,on=keys,validate='one_to_one')
    if not np.allclose(a.line,a.anchor,rtol=0,atol=1e-9):raise RuntimeError("proxy anchor mismatch")
    a=a[(a.mu>0)&(a['var']>0)].copy()
    if len(a)<100001:raise RuntimeError("insufficient common cohort")
    blend=.7*a.anchor+.3*a.mu
    va=a['var']; vb=va*blend/a.mu
    # Exact Gaussian tail plus shared binomial draw: equivalent marginal 10k MC.
    # Common uniforms via inverse binomial CDF preserve paired sampling.
    from scipy.stats import binom
    u=np.random.default_rng(20261203).random(len(a))
    pa=binom.ppf(u,10000,ndtr((blend-a.line)/np.sqrt(va)))/10000
    pb=binom.ppf(u,10000,ndtr((blend-a.line)/np.sqrt(vb)))/10000
    actual_more=(a.actual>a.line).to_numpy()
    inherited=a.direction.eq('MORE').to_numpy()
    mc_side=a.direction_mc.eq('MORE').to_numpy()
    independent=pb>.5
    models={'Analytical':(inherited,a.probability.to_numpy()),'MC_V1_proxy':(mc_side,a.probability_mc.to_numpy()),'MC_V2_A_proxy':(inherited,np.where(inherited,pa,1-pa)),'MC_V2_B_proxy':(inherited,np.where(inherited,pb,1-pb)),'MC_V2_Independent_proxy':(independent,np.where(independent,pb,1-pb))}
    metrics={}
    for name,(side,p) in models.items():
        y=(side==actual_more).astype(int)
        q=np.clip(p,1e-6,1-1e-6)
        metrics[name]=dict(n=len(y),wins=int(y.sum()),accuracy=float(y.mean()),hit_rate=float(y.mean()),threshold_accuracy=float(((p>=.5)==y).mean()),brier=float(np.mean((p-y)**2)),log_loss=float(-np.mean(y*np.log(q)+(1-y)*np.log1p(-q))))
        a[name+'_p']=p;a[name+'_more']=side;a[name+'_win']=y
    report=dict(original_n=211341,matched_n=len(a),by_stat=a.groupby('stat').size().to_dict(),hashes=hashes,synthetic_dates=int(a.synthetic_date.sum()),disagreements=int((independent!=inherited).sum()),metrics=metrics,method='Single-stat Gaussian V2 adaptation; rolling15 mean proxy anchor; 30 prior appearances; no actual market odds; MC V1 is original proxy MC; common binomial quantiles, not full joint simulations')
    print('FIVE_PROXY_RESULTS',json.dumps(report),flush=True)
    a.to_csv('five_proxy_rows.csv',index=False)
    with open('five_proxy_results.json','w') as f:json.dump(report,f,indent=2)

if __name__=='__main__':main()
