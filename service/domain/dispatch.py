"""Re-route held group meals whose delivery district was withdrawn.

A withdrawn delivery district usually survives in another region's map, so
alternates are looked up across regions. A replacement is the original order
swapped whole: same delivery date, same district and the same meal standard,
with the original booked total (delivery included) as the price ceiling.

A backup is recorded before anything is reserved. Ordinary recall and holds
share the same remaining servings pool, so every read rechecks a candidate
against the live offer revision, capacity revision and shared remainder.
Confirmed destinations stay fixed; pending orders are packed again on every read
so the most whole orders get a destination. A confirmation reserves the alternate
first and only then releases the original.
"""

import hashlib
import json

from . import capacity, commitments, offers, recall, territory
from .territory import integer, key


STATUS_CANDIDATE = "candidate"
STATUS_CONFIRMED = "confirmed"

REASONS = {
    "offer-missing": "The alternate offer no longer exists.",
    "offer-revision-changed": "The alternate offer's published terms changed; repeat the replacement request.",
    "offer-inactive": "The alternate offer's latest published revision is inactive.",
    "capacity-missing": "No fulfillment capacity is published for the alternate on this delivery date.",
    "fulfillment-blocked": "A dispatcher has blocked fulfillment for the alternate on this delivery date.",
    "capacity-revision-changed": "The alternate capacity changed; repeat the replacement request.",
    "unserved-district": "The alternate's region no longer covers the original delivery district.",
    "offer-district": "The alternate offer does not serve the original delivery district.",
    "outside-menu-window": "The original delivery date is outside the alternate offer's service dates.",
    "too-short-notice": "The alternate requires more advance notice than the original quote gave.",
    "party-size": "The order size falls outside the alternate offer's quoted range.",
    "unmatched-diet": "The alternate does not include all diet codes of the original order.",
    "above-budget": "The alternate total including delivery exceeds the original booked price.",
    "quote-stale": "The stored alternate quote no longer matches the offer terms.",
    "capacity-short": "The shared remaining capacity is below the order size.",
}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_dispatch_targets(
            booking_id TEXT PRIMARY KEY REFERENCES catering_commitments(booking_id),
            district TEXT NOT NULL,
            served_on TEXT NOT NULL,
            servings INTEGER NOT NULL CHECK(servings > 0),
            original_quote_cents INTEGER NOT NULL CHECK(original_quote_cents > 0),
            original_region TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS catering_dispatch_candidates(
            booking_id TEXT NOT NULL REFERENCES catering_dispatch_targets(booking_id),
            offer_id TEXT NOT NULL,
            served_on TEXT NOT NULL,
            servings INTEGER NOT NULL CHECK(servings > 0),
            capacity_revision INTEGER NOT NULL CHECK(capacity_revision > 0),
            offer_revision INTEGER NOT NULL CHECK(offer_revision > 0),
            quote_cents INTEGER NOT NULL CHECK(quote_cents > 0),
            status TEXT NOT NULL CHECK(status IN ('candidate','confirmed')),
            replacement_booking_id TEXT,
            PRIMARY KEY(booking_id, offer_id),
            CHECK((status = 'candidate' AND replacement_booking_id IS NULL)
               OR (status = 'confirmed' AND replacement_booking_id IS NOT NULL)),
            FOREIGN KEY(offer_id) REFERENCES catering_live_offers(offer_id)
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS catering_dispatch_candidate_pool
        ON catering_dispatch_candidates(status, offer_id, served_on)
    """)


# --- stored rows ------------------------------------------------------------

def _target(db, booking_id):
    return db.execute(
        "SELECT * FROM catering_dispatch_targets WHERE booking_id = ?", (booking_id,),
    ).fetchone()


def _candidates(db, booking_id):
    return db.execute("""
        SELECT * FROM catering_dispatch_candidates
        WHERE booking_id = ? ORDER BY quote_cents, offer_id
    """, (booking_id,)).fetchall()


def _original(db, booking_id):
    row = commitments.lookup(db, booking_id)
    if row is None:
        return {"booking_id": booking_id, "found": False}
    return {**commitments.view(row), "found": True}


def _terms(db, booking_id):
    row = commitments.lookup(db, booking_id)
    if row is None:
        raise ValueError("original booked order not found")
    return json.loads(row["request"])


def _alternate_booking_id(booking_id, offer_id):
    # Deterministic, so a retried confirmation addresses the same alternate hold.
    digest = hashlib.sha256(f"{booking_id}\x00{offer_id}".encode("utf-8")).hexdigest()
    return "rep-" + digest[:44]


# --- candidate evaluation ---------------------------------------------------

def _query(terms, offer, district, ceiling):
    """The original order's request, retargeted at the alternate's region.

    The dish-name query is dropped because an alternate supplier will not carry
    the same dish name; the delivery date, party size and diet codes of the
    original order are kept, and the original booked total is the budget.
    """
    return {
        "offer_id": offer.offer_id,
        "region": offer.region,
        "district": district,
        "served_on": terms["served_on"],
        "ordered_on": terms["ordered_on"],
        "servings": terms["servings"],
        "diets": terms["diets"],
        "budget_cents": ceiling,
    }


def validity(db, target, candidate):
    """Why a stored alternate quote can no longer stand, if it cannot.

    Shared-pool shortage is not reported here because it depends on the shares
    planned for other pending orders; packing decides that.
    """
    try:
        offer = offers.Offer.parse(offers.get(db, {"offer_id": candidate["offer_id"]}))
    except ValueError:
        return REASONS["offer-missing"]
    if offer.revision != candidate["offer_revision"]:
        return REASONS["offer-revision-changed"]
    if not offer.active:
        return REASONS["offer-inactive"]
    supply = capacity.inspect(db, offer.offer_id, candidate["served_on"])
    if supply is None:
        return REASONS["capacity-missing"]
    if supply["blocked"]:
        return REASONS["fulfillment-blocked"]
    if supply["revision"] != candidate["capacity_revision"]:
        return REASONS["capacity-revision-changed"]
    try:
        delivery = territory.read(db, offer.region)
    except ValueError:
        return REASONS["unserved-district"]
    if target["district"] not in delivery["districts"]:
        return REASONS["unserved-district"]
    if offer.quote(target["servings"]) != candidate["quote_cents"]:
        return REASONS["quote-stale"]
    if candidate["quote_cents"] > target["original_quote_cents"]:
        return REASONS["above-budget"]
    _, verdict = recall.evaluate_offer(db, _query(
        _terms(db, target["booking_id"]), offer, target["district"],
        target["original_quote_cents"]))
    return None if verdict.eligible() or verdict.reason == "capacity-short" else verdict.reason


# --- request ----------------------------------------------------------------

def _requested_offers(data):
    values = data.get("offers")
    if not isinstance(values, list) or not 1 <= len(values) <= 24:
        raise ValueError("offers must list one to twenty-four alternate quotes")
    parsed = []
    for value in values:
        if not isinstance(value, dict):
            raise ValueError("each alternate offer must be an object")
        parsed.append({
            "offer_id": key(value.get("offer_id"), "offer_id"),
            "expected_offer_revision": integer(
                value.get("expected_offer_revision"), "expected_offer_revision", 1),
            "expected_capacity_revision": integer(
                value.get("expected_capacity_revision"), "expected_capacity_revision", 1),
        })
    if len({row["offer_id"] for row in parsed}) != len(parsed):
        raise ValueError("offers contains duplicate offer ids")
    return parsed


def request(db, data):
    """Record backup alternate quotes for one held order; reserve nothing yet."""
    booking_id = key(data.get("booking_id"), "booking_id")
    referenced = _requested_offers(data)
    original = commitments.lookup(db, booking_id)
    if original is None:
        raise ValueError("original booked order not found")
    if original["status"] != "held":
        raise ValueError("original order is no longer held")
    terms = json.loads(original["request"])
    district, served_on, servings = terms["district"], terms["served_on"], terms["servings"]
    ceiling = original["quote_cents"]
    target = _target(db, booking_id)
    if target is not None and (target["district"], target["served_on"], target["servings"],
                               target["original_quote_cents"], target["original_region"]) != (
            district, served_on, servings, ceiling, terms["region"]):
        raise ValueError("booking id already belongs to a different replacement request")

    quotes = []
    for row in referenced:
        offer_id = row["offer_id"]
        current = offers.get(db, {"offer_id": offer_id})
        if current["revision"] != row["expected_offer_revision"]:
            raise ValueError("offer revision changed; repeat recall before requesting replacements")
        supply = capacity.inspect(db, offer_id, served_on)
        if supply is None:
            raise ValueError("no capacity snapshot for the alternate on the delivery date")
        if supply["revision"] != row["expected_capacity_revision"]:
            raise ValueError("capacity revision changed; repeat recall before requesting replacements")
        offer = offers.Offer.parse(current)
        _, verdict = recall.evaluate_offer(db, _query(terms, offer, district, ceiling))
        # A backup may be stored while the shared pool is short: it becomes
        # usable after capacity grows and the quote is re-requested.
        if verdict.reason not in (None, "capacity-short"):
            raise ValueError(f"alternate quote does not currently qualify: {verdict.reason}")
        quotes.append((offer_id, offer.revision, supply["revision"], verdict.quote_cents))

    if target is None:
        db.execute("""
            INSERT INTO catering_dispatch_targets
                (booking_id, district, served_on, servings, original_quote_cents, original_region)
            VALUES(?, ?, ?, ?, ?, ?)
        """, (booking_id, district, served_on, servings, ceiling, terms["region"]))
    listed = {row[0] for row in quotes}
    for candidate in _candidates(db, booking_id):
        if candidate["status"] == STATUS_CANDIDATE and candidate["offer_id"] not in listed:
            db.execute("""
                DELETE FROM catering_dispatch_candidates
                WHERE booking_id = ? AND offer_id = ? AND status = 'candidate'
            """, (booking_id, candidate["offer_id"]))
    for offer_id, offer_revision, capacity_revision, quote_cents in quotes:
        # A confirmed destination is never rewritten: a purchaser fixed it.
        db.execute("""
            INSERT INTO catering_dispatch_candidates
                (booking_id, offer_id, served_on, servings, capacity_revision,
                 offer_revision, quote_cents, status, replacement_booking_id)
            VALUES(?, ?, ?, ?, ?, ?, ?, 'candidate', NULL)
            ON CONFLICT(booking_id, offer_id) DO UPDATE SET
                served_on = excluded.served_on, servings = excluded.servings,
                capacity_revision = excluded.capacity_revision,
                offer_revision = excluded.offer_revision, quote_cents = excluded.quote_cents
            WHERE catering_dispatch_candidates.status = 'candidate'
        """, (booking_id, offer_id, served_on, servings, capacity_revision,
              offer_revision, quote_cents))
    return detail(db, {"booking_id": booking_id})


# --- packing ----------------------------------------------------------------

def _pool_key(candidate):
    return candidate["offer_id"], candidate["served_on"]


def _pack(db, targets):
    """Repack pending orders against the shared remaining servings.

    Each order is swapped whole by one alternate, so an order is filled when one
    of its valid quotes fits in the pool it shares with ordinary holds. Orders
    with the fewest viable alternates go first; confirmed orders no longer
    compete for capacity.
    """
    rows, pools = [], {}
    for target in targets:
        booking_id = target["booking_id"]
        candidates = _candidates(db, booking_id)
        settled = any(row["status"] == STATUS_CONFIRMED for row in candidates)
        original = commitments.lookup(db, booking_id)
        if settled:
            state = "settled"
        elif original is None or original["status"] != "held":
            state = "cancelled"
        else:
            state = "pending"
        viable = []
        if state == "pending":
            for candidate in candidates:
                if validity(db, target, candidate) is not None:
                    continue
                pool = _pool_key(candidate)
                if pool not in pools:
                    supply = capacity.inspect(db, candidate["offer_id"], candidate["served_on"])
                    pools[pool] = supply["available"] if supply else 0
                if pools[pool] >= target["servings"]:
                    viable.append(candidate)
        rows.append({"target": target, "state": state, "viable": viable})

    selected = {}
    pending = sorted((row for row in rows if row["state"] == "pending"),
                     key=lambda row: (len(row["viable"]), row["target"]["servings"],
                                      row["target"]["booking_id"]))
    for row in pending:
        target = row["target"]
        _choose(db, target, row["viable"], pools, selected)
    # A later, tighter order can free capacity that lets an earlier skipped
    # order fit, so retry skipped orders until nothing more can be placed.
    progress = True
    while progress:
        progress = False
        for row in pending:
            if row["target"]["booking_id"] in selected:
                continue
            progress |= _choose(db, row["target"], row["viable"], pools, selected)
    return rows, selected


def _choose(db, target, viable, pools, selected):
    live = [candidate for candidate in viable
            if pools[_pool_key(candidate)] >= target["servings"]]
    if not live:
        return False
    chosen = min(live, key=lambda candidate: (
        candidate["quote_cents"], -pools[_pool_key(candidate)], candidate["offer_id"]))
    pools[_pool_key(chosen)] -= target["servings"]
    selected[target["booking_id"]] = chosen
    return True


# --- read-back --------------------------------------------------------------

def _detail(db, target, selected_offer_id=None):
    alternatives, destination = [], {"booking_id": None, "offer_id": None, "found": False}
    for candidate in _candidates(db, target["booking_id"]):
        reason = validity(db, target, candidate)
        if reason is None:
            supply = capacity.inspect(db, candidate["offer_id"], candidate["served_on"])
            if supply is None or supply["available"] < target["servings"]:
                reason = "capacity-short"
        if candidate["status"] == STATUS_CONFIRMED:
            destination = _destination(db, candidate)
        alternatives.append({
            "offer_id": candidate["offer_id"], "offer_revision": candidate["offer_revision"],
            "capacity_revision": candidate["capacity_revision"],
            "quote_cents": candidate["quote_cents"], "served_on": candidate["served_on"],
            "status": candidate["status"],
            "replacement_booking_id": candidate["replacement_booking_id"],
            "valid": reason is None, "reason": reason,
            "selected": candidate["offer_id"] == selected_offer_id,
        })
    return {
        "booking_id": target["booking_id"], "found": True,
        "district": target["district"], "served_on": target["served_on"],
        "servings": target["servings"],
        "original_quote_cents": target["original_quote_cents"],
        "original_region": target["original_region"],
        "original": _original(db, target["booking_id"]),
        "alternatives": alternatives, "destination": destination,
    }


def _destination(db, candidate):
    replacement_id = candidate["replacement_booking_id"]
    row = commitments.lookup(db, replacement_id) if replacement_id else None
    if row is None:
        return {"booking_id": replacement_id, "offer_id": candidate["offer_id"], "found": False}
    return {**commitments.view(row), "found": True}


def detail(db, data):
    booking_id = key(data.get("booking_id"), "booking_id")
    target = _target(db, booking_id)
    if target is None:
        return {"booking_id": booking_id, "found": False,
                "original": _original(db, booking_id), "alternatives": [],
                "destination": {"booking_id": None, "offer_id": None, "found": False}}
    return _detail(db, target)


def plan(db, data):
    filters = data.get("booking_ids")
    if filters is None:
        rows = db.execute("SELECT * FROM catering_dispatch_targets ORDER BY booking_id").fetchall()
        missing = []
    else:
        if not isinstance(filters, list) or not 1 <= len(filters) <= 100:
            raise ValueError("booking_ids must list one to one hundred booking ids")
        wanted = tuple(key(value, "booking_id") for value in filters)
        if len(wanted) != len(set(wanted)):
            raise ValueError("booking_ids contains duplicate booking ids")
        marks = ",".join("?" for _ in wanted)
        rows = db.execute(f"""
            SELECT * FROM catering_dispatch_targets
            WHERE booking_id IN ({marks}) ORDER BY booking_id
        """, wanted).fetchall()
        known = {row["booking_id"] for row in rows}
        # Read back every requested order, even when no target exists.
        missing = [booking_id for booking_id in wanted if booking_id not in known]

    packed, selected = _pack(db, rows)
    items, filled = [], 0
    for row in packed:
        target = row["target"]
        booking_id = target["booking_id"]
        chosen = selected.get(booking_id)
        outcome = ("settled" if row["state"] == "settled"
                   else "cancelled" if row["state"] == "cancelled"
                   else "planned" if chosen is not None else "unfilled")
        item = _detail(db, target, chosen["offer_id"] if chosen else None)
        item["outcome"] = outcome
        item["planned_quote_cents"] = chosen["quote_cents"] if chosen else None
        item["unfilled_servings"] = 0 if outcome in ("planned", "settled") else target["servings"]
        filled += outcome in ("planned", "settled")
        items.append(item)
    return {"items": items, "missing": missing, "found_count": len(items),
            "filled_count": filled, "unfilled_count": len(items) - filled}


# --- confirmation -----------------------------------------------------------

def confirm(db, data):
    """Fix one alternate destination, then release the original reservation.

    The read rechecks the quote against live versions and the shared remainder.
    The alternate hold is inserted with the guarded capacity check of the
    ordinary hold path, so a concurrent replan cannot oversell the shared pool.
    """
    booking_id = key(data.get("booking_id"), "booking_id")
    offer_id = key(data.get("offer_id"), "offer_id")
    expected = (integer(data.get("expected_offer_revision"), "expected_offer_revision", 1),
                integer(data.get("expected_capacity_revision"), "expected_capacity_revision", 1))
    target = _target(db, booking_id)
    if target is None:
        raise ValueError("unknown replacement request")
    candidate = next((row for row in _candidates(db, booking_id)
                      if row["offer_id"] == offer_id), None)
    if candidate is None:
        raise ValueError("unknown alternate quote")
    if candidate["status"] == STATUS_CONFIRMED:
        # A retry must not reserve the alternate or release the original again.
        return _detail(db, target)
    if any(row["status"] == STATUS_CONFIRMED for row in _candidates(db, booking_id)):
        raise ValueError("another alternate quote is already confirmed for this order")
    if (candidate["offer_revision"], candidate["capacity_revision"]) != expected:
        raise ValueError("alternate quote version changed; repeat the replacement plan")
    reason = validity(db, target, candidate)
    if reason is not None:
        raise ValueError(f"alternate quote is no longer valid: {reason}")
    supply = capacity.inspect(db, offer_id, candidate["served_on"])
    if supply is None or supply["available"] < target["servings"]:
        raise ValueError(f"alternate quote is no longer valid: {REASONS['capacity-short']}")

    alternate_id = _alternate_booking_id(booking_id, offer_id)
    existing = commitments.lookup(db, alternate_id)
    if existing is not None and existing["status"] != "held":
        raise ValueError("alternate hold was released; this destination cannot be confirmed")
    if existing is None:
        offer = offers.Offer.parse(offers.get(db, {"offer_id": offer_id}))
        commitments.hold(db, {
            **_query(_terms(db, booking_id), offer, target["district"],
                     target["original_quote_cents"]),
            "booking_id": alternate_id,
            "offer_id": offer_id,
            "expected_offer_revision": candidate["offer_revision"],
            "expected_capacity_revision": candidate["capacity_revision"],
        })
    # Reserve the alternate first; only then give the original servings back.
    original = commitments.lookup(db, booking_id)
    if original is not None and original["status"] == "held":
        commitments.release(db, {"booking_id": booking_id})
    db.execute("""
        UPDATE catering_dispatch_candidates
        SET status = 'confirmed', replacement_booking_id = ?
        WHERE booking_id = ? AND offer_id = ? AND status = 'candidate'
    """, (alternate_id, booking_id, offer_id))
    return _detail(db, target)
