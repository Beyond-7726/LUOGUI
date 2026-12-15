"""Usage-only compatibility policy: no user monetary budget or price claims."""
from luojia.s6_preflight import PriceSnapshot
from luojia.ai_task_store import now


def usage_only_price(public,model=None):
    # Zero is a legacy protocol placeholder, NOT a supplier price/free claim.
    return PriceSnapshot(public['provider'],model or public['model'],'0','0',public['endpoint'],now(),'usage-only-v1')


def usage_only(pricing):
    return isinstance(pricing,dict) and pricing.get('version')=='usage-only-v1'
