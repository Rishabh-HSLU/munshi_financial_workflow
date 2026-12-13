"""Independent oracle controls and supplementary subledger cases."""

import json
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import TestCase

from src.books import (
    Books,
    ScheduleInputs,
    StockLot,
    TradeItem,
    assert_tie_out,
    build_schedules,
    carry_forward,
    close_books,
    dump_snapshot,
    load_snapshot,
)
from src.books.models import Posting
from tests.test_books_core import ROOT, fixture, inputs


def valid():
    for path in sorted(ROOT.glob("*.json")):
        case = json.loads(path.read_text())
        if case["outcome"] == "VALID_TB":
            yield case, close_books(inputs(case))


def sample(entity="company_sch3_div1", **amounts):
    lines = [
        Posting(account=k, dr=max(D(v), D(0)), cr=max(-D(v), D(0)))
        for k, v in amounts.items()
    ]
    return close_books(
        Books(
            entity=entity,
            period_end="2026-03-31",
            opening_balances=(),
            vouchers=[dict(date="2026-03-31", purpose="Record activity", lines=lines)],
        )
    )


class Schedules(TestCase):
    def test_all_oracles(self):
        count = 0
        for case, closed in valid():
            with self.subTest(case=case["case_id"]):
                s = build_schedules(closed)
                self.assertEqual(
                    set(s), set("AS10 Ageing AS2 AS9 AS22 AS5 AS18 AS29".split())
                )
                tb = {
                    p["account"]: D(p["dr"]) - D(p["cr"]) for p in case["expected_tb"]
                }

                def balance(k, tb=tb):
                    return tb.get(k, D("0.00"))

                self.assertEqual(
                    s["AS10"]["net"],
                    balance("Plant") + balance("Accumulated depreciation"),
                )
                for side, name, sign in (
                    ("AR", "Trade receivables", 1),
                    ("AP", "Trade payables", -1),
                ):
                    self.assertEqual(
                        sum(s["Ageing"][side]["buckets"].values()), sign * balance(name)
                    )
                self.assertEqual(s["AS2"]["carrying"], balance("Inventory"))
                self.assertEqual(
                    s["AS9"]["customer_advances"], -balance("Customer advances")
                )
                transferred = sum(
                    D(p["dr"])
                    for e in case["expected_closing_entries"]
                    for p in e["lines"]
                    if p["account"] == "Fee income"
                )
                self.assertEqual(
                    s["AS9"]["net"],
                    transferred - balance("Fee income") - balance("Service revenue"),
                )
                for key, account, sign in (
                    ("non_current_dta", "Non-current DTA", 1),
                    ("non_current_dtl", "Non-current DTL", -1),
                ):
                    self.assertEqual(s["AS22"].get(key, 0), sign * balance(account))
                facts = case["facts"]
                self.assertEqual(
                    s["AS5"]["net_expense"],
                    D(facts.get("expected_prior_period_disclosure", "0")),
                )
                related = s["AS18"]["transactions"]
                self.assertEqual(len(related), int("expected_disclosure" in facts))
                if related:
                    self.assertEqual(related[0]["expense"], balance("Rent"))
                    self.assertEqual(
                        related[0]["outstanding"], -balance("Rent payable")
                    )
                self.assertEqual(
                    s["AS29"]["provisions"],
                    {k: -v for k, v in tb.items() if k.endswith(" provision")},
                )
                self.assertEqual(s["AS29"]["contingencies"], {})
                count += 1
        self.assertEqual(count, 20)

    def test_schedule_paise_drift(self):
        closed = close_books(fixture("llp_related_party"))
        for hook, path in {
            "AS10": ("net",),
            "Ageing": ("AR", "buckets", "<=6m"),
            "AS2": ("carrying",),
            "AS9": ("net",),
            "AS22": ("current",),
            "AS5": ("net_expense",),
            "AS18": ("transactions", 0, "expense"),
            "AS29": ("provisions", "Legal provision"),
        }.items():
            with self.subTest(hook=hook):
                schedules = build_schedules(closed)
                assert_tie_out(closed, schedules)
                row = schedules[hook]
                for key in path[:-1]:
                    row = row[key]
                row[path[-1]] = row.get(path[-1], D("0.00")) + D("0.01")
                with self.assertRaisesRegex(ValueError, hook):
                    assert_tie_out(closed, schedules)

    def test_balanced_paise_drift_and_contingencies(self):
        closed = sample(Plant="100", Bank="-100")
        altered = sample(Plant="100.01", Bank="-100.01")
        with self.assertRaisesRegex(ValueError, "drift .*0.01"):
            build_schedules(closed.model_copy(update={"balances": altered.balances}))
        details = ScheduleInputs(contingencies={"Claim": "50"})
        self.assertEqual(
            build_schedules(closed, details)["AS29"]["contingencies"]["Claim"], 50
        )
        with self.assertRaisesRegex(ValueError, "Off-BS"):
            build_schedules(sample(Claim="-50", Bank="50"), details)
        with self.assertRaisesRegex(ValueError, "Off-BS"):
            build_schedules(sample(**{"Contingent liability": "-50", "Bank": "50"}))

    def test_ageing(self):
        trade = [
            TradeItem(
                side="AP", amount="10", due=day, msme=True, disputed=True, interest="1"
            )
            for day in (
                "2025-09-30",
                "2025-09-29",
                "2025-03-31",
                "2024-03-31",
                "2023-03-30",
            )
        ]
        amounts = {
            "Bank": "55",
            "Trade payables": "-50",
            "MSMED interest payable": "-5",
        }
        details = ScheduleInputs(trade=trade)
        for entity, expected in (
            ("company_sch3_div1", [0, 20, 10, 10, 10]),
            ("llp", [0, 10, 40]),
        ):
            ap = build_schedules(sample(entity, **amounts), details)["Ageing"]["AP"]
            self.assertEqual(list(ap["buckets"].values()), expected)
            self.assertTrue(all(row["msme"] and row["disputed"] for row in ap["items"]))
            self.assertEqual(ap["msmed_interest"], 5)
        trade[0] = trade[0].model_copy(update={"amount": D("10.01")})
        with self.assertRaisesRegex(ValueError, "Ageing AP drift .*0.01"):
            build_schedules(sample(**amounts), ScheduleInputs(trade=trade))
        ar = build_schedules(close_books(fixture("company_sch3_div1_ageing")))[
            "Ageing"
        ]["AR"]
        self.assertEqual(ar["buckets"]["not_due"], 8000)
        self.assertEqual(ar["buckets"]["<1y"], 15000)

    def test_inventory_and_revenue(self):
        lots = [
            StockLot(category=k, cost="10000", nrv=n)
            for k, n in zip(
                ("RM", "WIP", "FG"), ("6000", "12000", "10000"), strict=True
            )
        ]
        closed = close_books(fixture("proprietorship_inventory"))
        self.assertEqual(
            build_schedules(closed, ScheduleInputs(stock=lots))["AS2"]["categories"],
            {"RM": 6000, "WIP": 10000, "FG": 10000},
        )
        lots[0] = StockLot(category="RM", cost="10000", nrv="6000.01")
        with self.assertRaisesRegex(ValueError, "AS2 inventory"):
            build_schedules(closed, ScheduleInputs(stock=lots))
        sale = sample(
            **{
                "Bank": "120",
                "Sales": "-100",
                "Output GST": "-18",
                "Customer advances": "-2",
            }
        )
        self.assertEqual(
            build_schedules(sale)["AS9"],
            dict(net=100, gross=118, gst=18, customer_advances=2),
        )

    def test_tax(self):
        amounts = {"Current tax expense": "50", "Current tax payable": "-50"}
        self.assertEqual(
            build_schedules(sample("llp", **amounts))["AS22"],
            dict(current=50, payable=50),
        )
        self.assertEqual(build_schedules(sample(**amounts))["AS22"]["total"], 50)
        with self.assertRaisesRegex(ValueError, "deferred bridge"):
            build_schedules(sample(**{"Bank": "1", "Non-current DTL": "-1"}))
        with self.assertRaisesRegex(ValueError, "Current tax only"):
            build_schedules(sample("llp", **{"Bank": "1", "Non-current DTL": "-1"}))


class Snapshots(TestCase):
    def test_round_trip(self):
        entities = set()
        nominal = {
            "Service revenue",
            "Fee income",
            "Partner interest",
            "Partner commission",
            "Partner remuneration",
            "Rent",
            "Book depreciation",
            "Depreciation",
            "Stock write-down",
            "Warranty expense",
            "Deferred tax expense",
            "Deferred tax benefit",
            "Literacy expense",
            "Restricted grant income",
        }
        for case, closed in valid():
            with self.subTest(case=case["case_id"]):
                entities.add(closed.books.entity)
                payload = dump_snapshot(closed)
                data = json.loads(payload, parse_float=self.fail)
                ledger = load_snapshot(payload)
                self.assertEqual(ledger.net, carry_forward(closed).net)
                self.assertEqual(
                    ledger.books.start, closed.books.period_end + timedelta(days=1)
                )
                self.assertEqual(
                    ledger.books.period_end,
                    date(closed.books.period_end.year + 1, 3, 31),
                )
                self.assertEqual(sum(ledger.net.values()), D("0.00"))
                self.assertFalse(nominal.intersection(ledger.net))
                expected = {
                    p["account"]: D(p["dr"]) - D(p["cr"]) for p in case["expected_tb"]
                }
                target = {
                    "company_sch3_div1": "Retained earnings",
                    "proprietorship": "Owner capital",
                    "npo_trust": "General fund",
                }.get(closed.books.entity, "Undistributed surplus")
                residual = sum(expected.pop(k, 0) for k in nominal)
                if residual:
                    expected[target] = expected.get(target, 0) + residual
                self.assertEqual(dict(ledger.net), expected)
                for field in ("partner_grid", "funds"):
                    for k, v in data[field].items():
                        self.assertEqual(-D(v), expected[k])
                self.assertEqual(D(data["dta"]), expected.get("Non-current DTA", 0))
                self.assertEqual(D(data["dtl"]), -expected.get("Non-current DTL", 0))
        self.assertEqual(len(entities), 5)

    def test_block_and_rejections(self):
        closed = close_books(fixture("proprietorship_plant"))
        payload = dump_snapshot(closed)
        self.assertEqual(carry_forward(closed).books.facts.tax_opening_wdv, 71000)
        self.assertEqual(json.loads(payload)["tax_wdv"], "71000.00")
        with self.assertRaisesRegex(ValueError, "UNBALANCED_OPENING"):
            load_snapshot(payload.replace('"80000.00"', '"80000.01"', 1))
        with self.assertRaisesRegex(ValueError, "decimal strings"):
            load_snapshot(payload.replace('"71000.00"', "71000.00"))
        with self.assertRaisesRegex(ValueError, "ppe_gross"):
            load_snapshot(json.dumps(dict(json.loads(payload), ppe_gross="80000.01")))
