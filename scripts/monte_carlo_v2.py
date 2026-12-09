"""Research only: correlated continuous moment model, not discrete box scores."""
import numpy as np
import pandas as pd
from scipy.optimize import brentq
from scipy.stats import poisson

from power_devig import power_devig

MC_V2_ANCHOR_SOURCE = "oddspapi"

STATS = ["PTS","REB","AST","STL","BLK","TOV"]
WEIGHTS = np.array([1,1.2,1.5,3,3,-1])
RUNS = 10000

def implied_mean(line, p):
    # Conditional no-vig over probability, excluding integer-line pushes.
    if not np.isfinite(line) or line <= 0 or not 0 < p < 1:
        raise ValueError("invalid anchor")
    def objective(mu):
        a = poisson.sf(np.floor(line),mu)
        b = poisson.cdf(np.ceil(line)-1,mu)
        return a/(a+b)-p
    return brentq(objective,1e-8,max(500,line*30+100))

def simulate_synthetic_pinnacle_fantasy(history, cutoff, anchors, line, direction, seed, *, history_override=None):
    h = pd.DataFrame(history if history_override is None else history_override)
    h["GAME_DATE"] = pd.to_datetime(h["GAME_DATE"],utc=True,errors="coerce")
    # Date-only logs cannot establish same-day chronology: exclude cutoff UTC date.
    h = h[h.GAME_DATE < pd.Timestamp(cutoff).normalize()].sort_values("GAME_DATE",ascending=False).drop_duplicates("GAME_ID")
    h = h[["MIN",*STATS]].apply(pd.to_numeric,errors="coerce").dropna()
    h = h[(h.MIN>0)&(h.MIN<=70)&(h[STATS]>=0).all(axis=1)].head(30)
    if len(h)!=30 or set(anchors)!=set(STATS[:3]):
        raise ValueError("requires 30 appearances and three anchors")
    x=h[STATS].to_numpy(float)
    mu=x.mean(axis=0)
    cov=np.cov(x,rowvar=False,ddof=1)
    market=mu.copy()
    for i,s in enumerate(STATS[:3]):
        market[i]=implied_mean(*anchors[s])
    blend=.7*market+.3*mu
    # A retains covariance; B rescales each marginal variance by mean ratio.
    if np.any((mu[:3]<=0)&(blend[:3]>0)):
        raise ValueError("undefined historical Fano factor")
    ratio=np.divide(blend,mu,out=np.ones_like(mu),where=mu>0)
    scale=np.sqrt(ratio)
    cov_b=cov*np.outer(scale,scale)
    rng=np.random.default_rng(seed)
    z=rng.standard_normal(RUNS)
    result={"historical_mean":float(mu@WEIGHTS),"synthetic_mean":float(market@WEIGHTS),"blended_mean":float(blend@WEIGHTS)}
    for name,c in (("A",cov),("B",cov_b)):
        var=float(WEIGHTS@c@WEIGHTS)
        if not np.isfinite(var) or var<=0:
            raise ValueError("invalid fantasy variance")
        # Scalar projection of correlated Gaussian stats is exactly Gaussian.
        scores=result["blended_mean"]+np.sqrt(var)*z
        # Continuous approximation: no discrete push mass.
        result[name]=float(np.mean(scores>line) if direction=="MORE" else np.mean(scores<line))
        result["variance_"+name]=var
    return result
