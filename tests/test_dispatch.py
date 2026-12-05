import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from service.application import Application
from service.domain import capacity, commitments, dispatch, offers, territory, workflow
from service.errors import ServiceError

from tests.test_territory import BOOKING, MENU, QUOTE, ROOM, TERRITORY, Workspace

ORIGINAL_DAY = QUOTE["served_on"]


def alternate(code, *, price=1500, delivery=500, minimum=20, maximum=250,
              districts=("pier", "park", "gate"), start="2026-12-01", active=True,
              region="harbor"):
    return {
        "offer_id": code, "revision": 1, "supplier": "quince", "name": "Hot Lunch",
        "region": region, "districts": list(districts), "diets": ["vegan", "halal"],
        "price_cents": price, "delivery_cents": delivery,
        "minimum": minimum, "maximum": maximum, "notice_days": 2,
        "start": start, "end": "2026-12-31", "active": active,
    }


def quote_for(code, revision=1, capacity_revision=1):
    return {"offer_id": code, "expected_offer_revision": revision,
            "expected_capacity_revision": capacity_revision}


def stock(code, total, revision=1, blocked=False, served_on=ORIGINAL_DAY):
    return {"offer_id": code, "served_on": served_on, "revision": revision,
            "total": total, "blocked": blocked}


ALT_HOLD = {**QUOTE, "region": "harbor", "district": "pier"}


class ReplacementWorkspace(Workspace):
    ORDERS = (("hold-a", BOOKING),)
    # Extra reservations taken from the original offer before it is withdrawn.
    EXTRA_ORIGINAL = 240

    def setUp(self):
        super().setUp()
        created = 100 + self.EXTRA_ORIGINAL
        if self.EXTRA_ORIGINAL:
            capacity.publish(self.db, {**ROOM, "revision": 2, "total": created})
        # Already-reserved orders exist before the delivery area is withdrawn.
        for booking_id, data in self.ORDERS:
            commitments.hold(self.db, {**data, "expected_capacity_revision": 2})
        territory.publish(self.db, {**TERRITORY, "revision": 2, "districts": ["park"]})
        # A second region still covers pier, so substitutes come from across regions.
        territory.publish(self.db, {"region": "harbor", "revision": 1,
                                    "districts": ["pier", "park", "gate"]})
        offers.publish(self.db, alternate("gate-kitchen"))
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 1, "total": 60})
        offers.publish(self.db, alternate("park-kitchen", price=1600, delivery=400))
        capacity.publish(self.db, {"offer_id": "park-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 1, "total": 60})
        self.original_total = 108500

    def request(self, *codes, booking_id="hold-a"):
        return dispatch.request(self.db, {
            "booking_id": booking_id, "offers": [quote_for(code) for code in codes],
        })


class ReplacementRequestTests(ReplacementWorkspace):
    def test_request_keeps_date_district_servings_and_price_ceiling(self):
        result = self.request("gate-kitchen", "park-kitchen")
        self.assertTrue(result["found"])
        self.assertEqual((result["served_on"], result["district"], result["servings"]),
                         (ORIGINAL_DAY, "pier", 60))
        self.assertEqual(result["original_quote_cents"], self.original_total)
        # Ranked by delivery-inclusive total, then offer id.
        self.assertEqual([row["offer_id"] for row in result["alternatives"]],
                         ["gate-kitchen", "park-kitchen"])

    def test_alternate_including_delivery_may_not_exceed_original_total(self):
        offers.publish(self.db, alternate("over-budget", price=1801, delivery=500))
        capacity.publish(self.db, stock("over-budget", 60))
        with self.assertRaisesRegex(ValueError, "does not currently qualify"):
            self.request("over-budget")

    def test_exactly_matching_original_total_is_accepted(self):
        offers.publish(self.db, alternate("exact", price=1800, delivery=500))
        capacity.publish(self.db, stock("exact", 60))
        result = self.request("exact")
        self.assertEqual(result["alternatives"][0]["quote_cents"], self.original_total)

    def test_alternate_withdraws_from_the_original_district(self):
        territory.publish(self.db, {"region": "harbor", "revision": 2, "districts": ["park"]})
        offers.publish(self.db, {**alternate("gate-kitchen"), "revision": 2,
                                 "districts": ["park"]})
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 300})
        with self.assertRaisesRegex(ValueError, "does not currently qualify"):
            dispatch.request(self.db, {"booking_id": "hold-a", "offers": [
                quote_for("gate-kitchen", revision=2, capacity_revision=2)]})

    def test_backup_can_be_held_before_the_original_district_is_withdrawn(self):
        result = self.request("gate-kitchen")
        self.assertTrue(result["alternatives"][0]["valid"])

    def test_alternate_must_serve_the_original_district_itself(self):
        offers.publish(self.db, alternate("park-only", districts=("park",)))
        capacity.publish(self.db, stock("park-only", 60))
        with self.assertRaisesRegex(ValueError, "does not currently qualify"):
            self.request("park-only")

    def test_whole_order_must_fit_the_alternate_range(self):
        offers.publish(self.db, alternate("small-orders", maximum=40))
        capacity.publish(self.db, stock("small-orders", 60))
        with self.assertRaisesRegex(ValueError, "does not currently qualify"):
            self.request("small-orders")

    def test_stale_versions_are_rejected_before_anything_is_recorded(self):
        offers.publish(self.db, {**alternate("gate-kitchen"), "revision": 2})
        with self.assertRaisesRegex(ValueError, "offer revision changed"):
            self.request("gate-kitchen")
        self.assertFalse(dispatch.detail(self.db, {"booking_id": "hold-a"})["found"])

    def test_blocked_alternate_is_a_hard_disqualifier(self):
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 300, "blocked": True})
        with self.assertRaisesRegex(ValueError, "does not currently qualify"):
            dispatch.request(self.db, {"booking_id": "hold-a", "offers": [
            quote_for("gate-kitchen", capacity_revision=2)]})

    def test_short_shared_pool_is_backed_up_but_not_yet_valid(self):
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 59})
        result = dispatch.request(self.db, {"booking_id": "hold-a", "offers": [
            quote_for("gate-kitchen", capacity_revision=2)]})
        self.assertFalse(result["alternatives"][0]["valid"])
        self.assertEqual(result["alternatives"][0]["reason"], "capacity-short")

    def test_repeating_a_request_is_idempotent_and_drops_removed_backups(self):
        self.request("gate-kitchen", "park-kitchen")
        again = self.request("gate-kitchen")
        self.assertEqual([row["offer_id"] for row in again["alternatives"]], ["gate-kitchen"])

    def test_original_must_still_be_held(self):
        commitments.release(self.db, BOOKING)
        with self.assertRaisesRegex(ValueError, "no longer held"):
            self.request("gate-kitchen")

    def test_unknown_original_is_reported_not_guessed(self):
        result = dispatch.detail(self.db, {"booking_id": "no-such-order"})
        self.assertEqual((result["found"], result["original"]["found"]), (False, False))


class ReplacementPlanTests(ReplacementWorkspace):

    def test_plan_prefers_the_cheapest_valid_delivery_inclusive_quote(self):
        self.request("gate-kitchen", "park-kitchen")
        plan = dispatch.plan(self.db, {})
        item = plan["items"][0]
        self.assertEqual((item["outcome"], item["planned_quote_cents"]), ("planned", 90500))
        chosen = next(row for row in item["alternatives"] if row["selected"])
        self.assertEqual(chosen["offer_id"], "gate-kitchen")

    def test_confirmed_order_is_fixed_and_pending_orders_reflow(self):
        self.request("gate-kitchen")
        dispatch.confirm(self.db, {"booking_id": "hold-a", "offer_id": "gate-kitchen",
                                   "expected_offer_revision": 1,
                                   "expected_capacity_revision": 1})
        plan = dispatch.plan(self.db, {})
        settled = next(row for row in plan["items"] if row["booking_id"] == "hold-a")
        self.assertEqual(settled["outcome"], "settled")
        self.assertTrue(settled["destination"]["found"])
        self.assertEqual(settled["destination"]["offer_id"], "gate-kitchen")

    def test_plan_repacks_pending_orders_when_capacity_changes(self):
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 59})
        dispatch.request(self.db, {"booking_id": "hold-a", "offers": [
            quote_for("gate-kitchen", capacity_revision=2)]})
        self.assertEqual(dispatch.plan(self.db, {})["items"][0]["outcome"], "unfilled")
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 3, "total": 60})
        # A new capacity revision invalidates the stored quote until re-requested.
        dispatch.request(self.db, {"booking_id": "hold-a", "offers": [
            quote_for("gate-kitchen", capacity_revision=3)]})
        self.assertEqual(dispatch.plan(self.db, {})["items"][0]["outcome"], "planned")

    def test_ordinary_and_backup_reads_share_the_same_pool(self):
        # A 40-serving ordinary hold leaves only 20 of the 60, so the re-route
        # cannot be planned and the shortfall is explained.
        commitments.hold(self.db, {**BOOKING, "booking_id": "plain", "region": "harbor",
                                   "offer_id": "gate-kitchen", "servings": 40,
                                   "expected_offer_revision": 1,
                                   "expected_capacity_revision": 1})
        self.request("gate-kitchen")
        item = dispatch.plan(self.db, {})["items"][0]
        self.assertEqual(item["outcome"], "unfilled")
        self.assertEqual(item["unfilled_servings"], 60)

    def test_plan_reports_requested_ids_without_a_record(self):
        self.request("gate-kitchen")
        plan = dispatch.plan(self.db, {"booking_ids": ["hold-a", "ghost"]})
        self.assertEqual(plan["missing"], ["ghost"])
        self.assertEqual(plan["found_count"], 1)

    def test_remaining_pending_decides_whether_a_backup_is_usable(self):
        # The same 100-serving pool is shared with 40 servings already booked
        # by an ordinary hold, so only 60 remain for the whole re-route.
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 100})
        commitments.hold(self.db, {**BOOKING, "booking_id": "plain", "region": "harbor",
                                   "offer_id": "gate-kitchen", "servings": 40,
                                   "expected_offer_revision": 1,
                                   "expected_capacity_revision": 2})
        dispatch.request(self.db, {"booking_id": "hold-a", "offers": [
            quote_for("gate-kitchen", capacity_revision=2)]})
        self.assertEqual(dispatch.plan(self.db, {})["items"][0]["outcome"], "planned")
        commitments.hold(self.db, {**BOOKING, "booking_id": "plain-2", "region": "harbor",
                                   "offer_id": "gate-kitchen", "servings": 20,
                                   "expected_offer_revision": 1,
                                   "expected_capacity_revision": 2})
        item = dispatch.plan(self.db, {})["items"][0]
        self.assertEqual(item["outcome"], "unfilled")
        self.assertEqual(item["alternatives"][0]["reason"], "capacity-short")
        with self.assertRaisesRegex(ValueError, "no longer valid"):
            dispatch.confirm(self.db, {"booking_id": "hold-a", "offer_id": "gate-kitchen",
                                       "expected_offer_revision": 1,
                                       "expected_capacity_revision": 2})

    def test_plan_marks_a_released_original_as_cancelled(self):
        self.request("gate-kitchen")
        commitments.release(self.db, BOOKING)
        plan = dispatch.plan(self.db, {})
        self.assertEqual(plan["items"][0]["outcome"], "cancelled")
        self.assertEqual(plan["filled_count"], 0)


class TwoOrderPlanTests(ReplacementWorkspace):
    """Packing tests need both orders reserved before the district is withdrawn."""
    ORDERS = (("hold-a", BOOKING), ("hold-b", {**BOOKING, "booking_id": "hold-b"}))

    def test_shared_pool_fills_the_most_whole_orders(self):
        # One shared pool of 100 servings cannot cover two 60-serving orders.
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 100})
        for booking_id in ("hold-a", "hold-b"):
            dispatch.request(self.db, {"booking_id": booking_id, "offers": [
                quote_for("gate-kitchen", capacity_revision=2)]})
        plan = dispatch.plan(self.db, {})
        self.assertEqual((plan["filled_count"], plan["unfilled_count"]), (1, 1))

    def test_two_pools_let_both_orders_fill(self):
        # hold-a prefers gate-kitchen; hold-b then uses the second pool.
        for booking_id in ("hold-a", "hold-b"):
            self.request("gate-kitchen", "park-kitchen", booking_id=booking_id)
        plan = dispatch.plan(self.db, {})
        self.assertEqual((plan["filled_count"], plan["unfilled_count"]), (2, 0))

    def test_confirmed_order_no_longer_competes_for_the_shared_pool(self):
        # 100 shared servings: hold-a is fixed first, leaving hold-b 40 short.
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 100})
        for booking_id in ("hold-a", "hold-b"):
            dispatch.request(self.db, {"booking_id": booking_id, "offers": [
                quote_for("gate-kitchen", capacity_revision=2)]})
        dispatch.confirm(self.db, {"booking_id": "hold-a", "offer_id": "gate-kitchen",
                                   "expected_offer_revision": 1,
                                   "expected_capacity_revision": 2})
        plan = dispatch.plan(self.db, {})
        outcomes = {row["booking_id"]: row["outcome"] for row in plan["items"]}
        self.assertEqual(outcomes, {"hold-a": "settled", "hold-b": "unfilled"})


class ReplacementConfirmationTests(ReplacementWorkspace):
    def confirm(self, code="gate-kitchen", **extra):
        return dispatch.confirm(self.db, {"booking_id": "hold-a", "offer_id": code,
                                          "expected_offer_revision": 1,
                                          "expected_capacity_revision": 1, **extra})

    def test_confirm_reserves_alternate_then_releases_original(self):
        self.request("gate-kitchen")
        result = self.confirm()
        self.assertTrue(result["destination"]["found"])
        self.assertEqual(result["destination"]["status"], "held")
        self.assertEqual(result["destination"]["servings"], 60)
        self.assertEqual(result["original"]["status"], "released")
        self.assertEqual(capacity.get(self.db, stock("gate-kitchen", 60))["reserved"], 60)
        self.assertEqual(capacity.get(self.db, ROOM)["reserved"], 0)

    def test_confirmed_destination_reads_back_with_its_hold(self):
        self.request("gate-kitchen")
        self.confirm()
        status = dispatch.detail(self.db, {"booking_id": "hold-a"})
        self.assertTrue(status["destination"]["found"])
        self.assertEqual(status["destination"]["quote_cents"], 90500)
        self.assertEqual([row["status"] for row in status["alternatives"]], ["confirmed"])

    def test_retrying_a_confirmation_does_not_double_book_or_release(self):
        self.request("gate-kitchen")
        first = self.confirm()
        again = self.confirm()
        self.assertEqual(again, first)
        self.assertEqual(capacity.get(self.db, stock("gate-kitchen", 60))["reserved"], 60)
        self.assertEqual(commitments.lookup(self.db, "hold-a")["status"], "released")

    def test_confirmation_rejects_a_stale_capacity_version(self):
        self.request("gate-kitchen")
        capacity.publish(self.db, {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                   "revision": 2, "total": 300})
        with self.assertRaisesRegex(ValueError, "no longer valid"):
            self.confirm()

    def test_confirmation_after_a_competing_order_took_the_pool_is_refused(self):
        self.request("gate-kitchen")
        # A plain recall hold consumes the whole alternate capacity first.
        commitments.hold(self.db, {**BOOKING, "booking_id": "competing",
                                   "region": "harbor", "offer_id": "gate-kitchen",
                                   "servings": 60, "expected_offer_revision": 1,
                                   "expected_capacity_revision": 1})
        with self.assertRaisesRegex(ValueError, "no longer valid"):
            self.confirm()

    def test_confirmation_of_a_second_alternate_is_refused(self):
        self.request("gate-kitchen", "park-kitchen")
        self.confirm("gate-kitchen")
        with self.assertRaisesRegex(ValueError, "already confirmed"):
            self.confirm("park-kitchen")

    def test_a_released_alternate_hold_cannot_be_reused(self):
        self.request("gate-kitchen")
        alternate_id = dispatch._alternate_booking_id("hold-a", "gate-kitchen")
        commitments.hold(self.db, {**BOOKING, "booking_id": alternate_id,
                                   "region": "harbor", "offer_id": "gate-kitchen",
                                   "servings": 60, "served_on": ORIGINAL_DAY})
        commitments.release(self.db, {"booking_id": alternate_id})
        with self.assertRaisesRegex(ValueError, "was released"):
            self.confirm()

    def test_concurrent_confirmations_never_oversell_the_shared_pool(self):
        with TemporaryDirectory() as folder:
            app = Application(Path(folder) / "replace.sqlite3", workflow.configure,
                              workflow.ACTIONS)
            seeded = [
                ("publish-territory", TERRITORY), ("publish-offer", MENU),
                ("publish-capacity", ROOM),
                ("publish-capacity", {**ROOM, "revision": 2, "total": 200}),
                ("publish-territory", {"region": "harbor", "revision": 1,
                                       "districts": ["pier", "park"]}),
                ("publish-offer", {**alternate("gate-kitchen"),
                                   "districts": ["pier", "park"]}),
                ("publish-capacity", {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                      "revision": 1, "total": 100}),
                ("hold-quote", {**BOOKING, "expected_capacity_revision": 2}),
                ("hold-quote", {**BOOKING, "booking_id": "hold-b", "servings": 60,
                                "expected_capacity_revision": 2}),
                ("publish-territory", {**TERRITORY, "revision": 2, "districts": ["park"]}),
            ]
            for action, data in seeded:
                app.dispatch(action, data)
            for booking_id in ("hold-a", "hold-b"):
                app.dispatch("request-replacements", {
                    "booking_id": booking_id, "offers": [quote_for("gate-kitchen")]})
            gate = Barrier(2)

            def confirm(booking_id):
                gate.wait(timeout=5)
                try:
                    app.dispatch("confirm-replacement", {
                        "booking_id": booking_id, "offer_id": "gate-kitchen",
                        "expected_offer_revision": 1, "expected_capacity_revision": 1})
                except ServiceError as error:
                    return error.status
                return 200

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = sorted(pool.map(confirm, ["hold-a", "hold-b"]))
            self.assertEqual(outcomes, [200, 422])
            with app.storage.connection() as db:
                supply = capacity.get(db, {"offer_id": "gate-kitchen",
                                           "served_on": ORIGINAL_DAY})
                self.assertEqual((supply["reserved"], supply["available"]), (60, 40))

    def test_a_stale_confirmation_is_refused_and_leaves_state_untouched(self):
        with TemporaryDirectory() as folder:
            app = Application(Path(folder) / "stale.sqlite3", workflow.configure,
                              workflow.ACTIONS)
            for action, data in (
                ("publish-territory", TERRITORY), ("publish-offer", MENU),
                ("publish-capacity", ROOM), ("hold-quote", BOOKING),
                ("publish-territory", {**TERRITORY, "revision": 2, "districts": ["park"]}),
                ("publish-territory", {"region": "harbor", "revision": 1,
                                       "districts": ["pier"]}),
                ("publish-offer", {**alternate("gate-kitchen"), "districts": ["pier"]}),
                ("publish-capacity", {"offer_id": "gate-kitchen", "served_on": ORIGINAL_DAY,
                                      "revision": 1, "total": 60}),
                ("request-replacements", {"booking_id": "hold-a",
                                          "offers": [quote_for("gate-kitchen")]}),
            ):
                app.dispatch(action, data)
            app.dispatch("publish-capacity", {"offer_id": "gate-kitchen",
                                              "served_on": ORIGINAL_DAY,
                                              "revision": 2, "total": 59})
            with self.assertRaises(ServiceError) as caught:
                app.dispatch("confirm-replacement", {
                    "booking_id": "hold-a", "offer_id": "gate-kitchen",
                    "expected_offer_revision": 1, "expected_capacity_revision": 1})
            self.assertEqual(caught.exception.status, 422)
            with app.storage.connection() as db:
                self.assertEqual(commitments.lookup(db, "hold-a")["status"], "held")
                self.assertEqual(capacity.get(db, {"offer_id": "gate-kitchen",
                                                   "served_on": ORIGINAL_DAY})["reserved"], 0)
