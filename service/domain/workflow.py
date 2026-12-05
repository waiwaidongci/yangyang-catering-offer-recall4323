"""Expose the catering quote workflow to the service action dispatcher."""

from . import capacity, commitments, dispatch, offers, recall, territory


def configure(db):
    territory.configure(db)
    offers.configure(db)
    capacity.configure(db)
    commitments.configure(db)
    dispatch.configure(db)


ACTIONS = {
    "publish-territory": territory.publish,
    "territory-history": territory.history,
    "publish-offer": offers.publish,
    "get-offer": offers.get,
    "offer-revisions": offers.revisions,
    "publish-capacity": capacity.publish,
    "capacity-status": capacity.get,
    "capacity-history": capacity.history,
    "capacity-coverage": capacity.coverage,
    "recall-offers": recall.search,
    "explain-offer": recall.explain,
    "recall-policy": recall.policy,
    "compare-serving-sizes": recall.compare_serving_sizes,
    "hold-quote": commitments.hold,
    "get-quote-hold": commitments.get,
    "release-quote": commitments.release,
    "quote-hold-activity": commitments.activity,
    "daily-quote-holds": commitments.daily_holds,
    "request-replacements": dispatch.request,
    "plan-replacements": dispatch.plan,
    "replacement-status": dispatch.detail,
    "confirm-replacement": dispatch.confirm,
}
