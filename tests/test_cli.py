import contextlib
import io
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

loader = SourceFileLoader("shopmaster_cli", str(ROOT / "bin" / "shopmaster"))
cli = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(cli)
# No case reads or writes the sign-ins really kept on the computer: a case that needs sign-ins points this at a folder of its own.
cli.ACCOUNTS_FILE = Path("/nonexistent/shop-master/accounts.json")


def offer(name, price, **extra):
    return {"id": name, "name": name, "price": price, "list": price, **extra}


def store(platform, name, offers, delivery=250, minimum=2500, **extra):
    return {
        "platform": platform, "key": name.lower(), "name": name, "url": f"https://example.test/{name.lower()}",
        "currency": "GEL", "open": True, "opens": "Opens at 09:00", "eta": "30-40 min", "distance": "1 km", "rating": "9.1",
        "caveat": None, "notes": [],
        "fees": [
            {"label": "Delivery", "segments": [[0, None, delivery, 0]]},
            {"label": "Small order", "segments": [[0, minimum, minimum, -1]]},
        ],
        "offers": offers, "failed": {}, **extra,
    }


def sample_run():
    return {
        "shape": cli.RUN_SHAPE, "at": "2026-11-27T03:00+04:00", "food": False, "signed_in": False, "point": {"lat": 41.69, "lon": 44.8, "label": "home"},
        "listed": None, "unsearched": {}, "matches": {"beta": {"rice": {"beta": {"name": "Beta", "kind": "grocery", "products": [["Rice 1kg", 800]]},
                                                      "corner": {"name": "Corner Shop", "kind": None, "products": [["Basmati 1kg", 950], ["Rice flour", 300]]}}},
                                    "alpha": {"rice": {}}},
        "picks": {}, "unread": {}, "issued": {"alpha": 1, "beta": 1},
        "wants": {"milk": {"count": 1, "queries": ["milk"]}, "eggs": {"count": 1, "queries": ["eggs"]}, "rice": {"count": 2, "queries": ["rice"]}},
        "stores": {
            "a1": store("alpha", "Alpha", {"milk": [offer("Chocolate milk 200ml", 300), offer("Milk 1L", 550)], "eggs": [offer("Eggs 10", 600)], "rice": []}),
            "b1": store("beta", "Beta", {"milk": [offer("Milk 1L", 560)], "eggs": [offer("Eggs 10", 590)], "rice": [offer("Rice 1kg", 800)]}),
        },
    }


def quiet(function, **options):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        function(SimpleNamespace(**options))
    return out.getvalue()


class ParseWant(unittest.TestCase):
    def test_packs_amounts_and_queries(self):
        self.assertEqual(cli.parse_want("eggs*2=eggs|კვერცხი"), ("eggs", {"count": 2, "queries": ["eggs", "კვერცხი"]}))
        self.assertEqual(cli.parse_want("milk"), ("milk", {"count": 1, "queries": ["milk"]}))
        self.assertEqual(cli.parse_want("eggs*20pc=eggs"), ("eggs", {"amount": [20, "pc"], "queries": ["eggs"]}))
        self.assertEqual(cli.parse_want("milk*2l=milk 1l"), ("milk", {"amount": [2000, "ml"], "queries": ["milk 1l"]}))
        self.assertEqual(cli.parse_want("rice*1.5kg=rice"), ("rice", {"amount": [1500, "g"], "queries": ["rice"]}))

    def test_what_cannot_be_bought_is_refused_with_a_message(self):
        for spec in ("eggs*two=eggs", "eggs*0=eggs", "eggs*-1=eggs", "milk*0.5=milk", "two words=milk", "a.b=milk"):
            with self.subTest(spec=spec), self.assertRaises(SystemExit) as refusal:
                cli.parse_want(spec)
            self.assertIn(spec, str(refusal.exception))


class Cli(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cli.RUN_FILE = Path(folder.name) / "run.json"
        cli.ACCOUNTS_FILE = Path(folder.name) / "accounts.json"
        cli.PLATFORMS = {"alpha": SimpleNamespace(), "beta": SimpleNamespace()}  # platforms that price nothing themselves
        cli.save(cli.RUN_FILE, sample_run())

    def solve(self, **options):
        return quiet(cli.solve, **{"max_stores": 2, "top": 3, "closed": False, **options})

    def change(self, mutate):
        run = sample_run()
        mutate(run)
        cli.save(cli.RUN_FILE, run)

    def test_first_candidate_stands_until_a_pick_replaces_it(self):
        self.assertIn("milk: 1 × Chocolate milk 200ml", self.solve())
        quiet(cli.pick, picks=["a1.milk=2"])
        self.assertNotIn("Chocolate", self.solve())

    def test_the_number_of_packs_multiplies_the_price_and_a_pick_can_override_it(self):
        self.assertIn("rice: 2 × Rice 1kg  16.00", self.solve())
        quiet(cli.pick, picks=["b1.rice=1x3"])
        self.assertIn("rice: 3 × Rice 1kg  24.00", self.solve())

    def test_an_amount_is_turned_into_packs_from_each_candidate_s_size(self):
        def ask_for_twenty(run):
            run["wants"]["eggs"] = {"amount": [20, "pc"], "queries": ["eggs"]}
            run["stores"]["a1"]["offers"]["eggs"] = [offer("Eggs", 700), offer("Eggs 10", 600, size=[10, "pc"]), offer("Eggs 15", 850, size=[15, "pc"])]
            run["stores"]["b1"]["offers"]["eggs"] = [offer("Egg, farm", 125)]
        self.change(ask_for_twenty)
        table = quiet(cli.show, ref=None, item=None)
        self.assertIn(" 1  Eggs  7.00  → size unknown", table)
        self.assertIn("*2  Eggs 10  [10 pc]  6.00 (0.60/pc)  → ×2", table)
        self.assertIn(" 3  Eggs 15  [15 pc]  8.50 (0.57/pc)  → ×2", table)
        self.assertIn("(none stands: no pack size here compares with the amount asked; pick one with its number, as in b1.eggs=1x2)", table)
        self.assertIn("eggs: 2 × Eggs 10 [10 pc]  12.00", self.solve(max_stores=1))
        self.assertNotIn("Egg, farm", self.solve())

    def test_a_pack_of_unknown_size_stands_only_with_a_number_to_buy(self):
        def ask_for_twenty(run):
            run["wants"]["eggs"] = {"amount": [20, "pc"], "queries": ["eggs"]}
            run["stores"]["b1"]["offers"]["eggs"] = [offer("Egg, farm", 125)]
        self.change(ask_for_twenty)
        with self.assertRaises(SystemExit) as refusal:
            quiet(cli.pick, picks=["b1.eggs=1"])
        self.assertIn("b1.eggs=1x2", str(refusal.exception))
        quiet(cli.pick, picks=["b1.eggs=1x20"])
        self.assertIn("eggs: 20 × Egg, farm  25.00", self.solve())

    def test_a_discount_for_several_units_applies_from_that_many(self):
        self.change(lambda run: run["stores"]["b1"]["offers"].update(rice=[offer("Rice 1kg", 800, bulk=[2, 200])]))
        self.assertIn("rice: 2 × Rice 1kg  12.00", self.solve())
        quiet(cli.pick, picks=["b1.rice=1x1"])
        self.assertIn("rice: 1 × Rice 1kg  8.00", self.solve())

    def test_a_campaign_s_discount_is_rounded_on_each_unit_as_checkout_rounds_it(self):
        # Measured on Wolt: 30% off from two units, three units of 9.95, charged 20.88 (6.96 each) where 30% of the line would give 20.89.
        self.change(lambda run: run["stores"]["b1"]["offers"].update(rice=[offer("Rice 1kg", 995, bulk=[2, 299])]))
        quiet(cli.pick, picks=["b1.rice=1x3"])
        self.assertIn("rice: 3 × Rice 1kg  20.88", self.solve())

    def test_more_than_one_order_may_take_is_said(self):
        self.change(lambda run: run["stores"]["b1"]["offers"].update(rice=[offer("Rice 1kg", 800, limit=3, stock=40)]))
        quiet(cli.pick, picks=["b1.rice=1x8"])
        self.assertIn("! rice: 8 wanted, and the store shows 3 as the most one order can take", self.solve())
        quiet(cli.pick, picks=["b1.rice=1x3"])
        self.assertNotIn("the most one order can take", self.solve())

    def test_a_run_made_signed_out_asks_nothing_in_the_shopper_s_name_though_they_are_signed_in(self):
        priced_for = []

        def quote(store, lines, lat, lon):
            priced_for.append(cli.PLATFORMS["beta"].ACCOUNT)
            return {"goods": None, "fees": [("Delivery", 250)], "offers": [], "mine": bool(cli.PLATFORMS["beta"].ACCOUNT), "note": None}
        cli.PLATFORMS = {"alpha": SimpleNamespace(), "beta": SimpleNamespace(quote=quote)}
        cli.save_accounts({"beta": {"token": "t"}})
        self.assertIn("for home, signed out; amounts in GEL", self.solve())
        self.assertEqual(set(map(type, priced_for)), {type(None)})
        self.change(lambda run: run.update(signed_in=True))
        report = self.solve()
        self.assertIn("for home, signed in; amounts in GEL", report)
        self.assertIn("(priced by Beta for your account)", report)

    def test_every_store_a_search_named_for_an_item_can_be_listed(self):
        # Where the stores read have the wrong thing, this is how the store with the right one is found: by what each store's match was.
        said = quiet(cli.matches, key="rice").splitlines()
        self.assertEqual(said, [
            "Beta: 2 stores matched rice; those with a name like w1 are in the run, the others can be added with gather --add --store",
            "  b1  Beta (grocery): Rice 1kg 8.00",
            "  beta:corner  Corner Shop: Basmati 1kg 9.50; Rice flour 3.00",
            "Alpha: no store matched rice"])
        with self.assertRaises(SystemExit) as stopped:
            quiet(cli.matches, key="broom")
        self.assertIn("broom: not an item of the run. Its items are milk, eggs, rice.", str(stopped.exception))

    def test_an_item_left_standing_nowhere_points_to_the_stores_that_matched_it(self):
        said = quiet(cli.pick, picks=["b1.rice=-"])
        self.assertIn("rice now stands at no store of the run. `matches rice` lists every store whose search named it.", said)
        self.assertIn("! rice: no open store in the run offers it. `matches rice` lists every store whose search named it.", self.solve())
        self.assertNotIn("stands at no store", quiet(cli.pick, picks=["a1.milk=2"]))

    def test_one_item_at_one_store_is_shown_with_what_tells_its_kind(self):
        self.change(lambda run: run["stores"]["b1"]["offers"].update(rice=[offer("Rice 1kg", 800, note="long grain", image="https://images.example/rice.jpg", link="https://shop.example/itemid-1")]))
        said = quiet(cli.show, ref="b1", item="rice")
        for line in ("long grain", "picture: https://images.example/rice.jpg", "link: https://shop.example/itemid-1"):
            self.assertIn(line, said)
        self.assertNotIn("milk", said.split("fees (")[1])
        self.assertNotIn("picture:", quiet(cli.show, ref="b1", item=None))

    def cart(self, **options):
        """Run `cart`; returns what it printed, or what it stopped with."""
        try:
            return quiet(cli.cart, **{"plan": 1, "replace": False, **options})
        except SystemExit as stopped:
            return str(stopped)

    def test_a_plan_s_baskets_go_into_the_shopper_s_carts_in_a_signed_in_run(self):
        written = []

        def fill_cart(store, lines, lat, lon, replace):
            written.append((store["name"], [(chosen["name"], count) for chosen, count in lines], replace))
            return {"lines": [("Tea", 1, 450)] + [(chosen["name"], count, chosen["price"] * count) for chosen, count in lines], "kept": 1, "absent": []}
        cli.PLATFORMS = {"alpha": SimpleNamespace(), "beta": SimpleNamespace(fill_cart=fill_cart)}
        cli.save_accounts({"beta": {"token": "t"}})
        self.solve()
        self.assertIn("This run was made signed out, and a cart is filled in the shopper's name.", self.cart())
        self.change(lambda run: run.update(signed_in=True))
        self.assertIn("There is no plan to take: solve first.", self.cart())
        self.assertIn("? not looked at yet: milk, eggs, rice. The platform's first match stands for each, and `pick` confirms or changes it.", self.solve())
        self.assertIn("Plan 1 has lines nobody has looked at (b1: milk, eggs, rice).", self.cart())   # nothing unjudged goes into a real cart
        self.assertEqual(written, [])
        quiet(cli.pick, picks=["b1.milk=1", "b1.eggs=1", "b1.rice=1"])
        self.assertNotIn("not looked at yet: milk", self.solve().split("\n2.")[0])
        said = self.cart()
        self.assertEqual(written, [("Beta", [("Milk 1L", 1), ("Eggs 10", 1), ("Rice 1kg", 2)], False)])
        for line in ("in your Beta cart now, 4 lines, 1 of them there before:", "2 × Rice 1kg  16.00", "Nothing is ordered. Each cart is checked and paid for in the app."):
            self.assertIn(line, said)
        self.assertIn("The last solve listed plans 1 to", self.cart(plan=9))
        quiet(cli.pick, picks=["b1.milk=1"])   # the plans no longer describe the run
        self.assertIn("There is no plan to take: solve first.", self.cart())

    def test_a_basket_the_tool_cannot_put_in_a_cart_is_listed_for_adding_by_hand(self):
        def refused(store, lines, lat, lon, replace):
            raise RuntimeError("Wolt refused a request made for your account, so the cart was not filled and your account is left alone")
        cli.PLATFORMS = {"alpha": SimpleNamespace(), "beta": SimpleNamespace(fill_cart=refused)}
        cli.save_accounts({"beta": {"token": "t"}})
        self.change(lambda run: (run.update(signed_in=True), run["stores"]["a1"]["offers"]["milk"][0].update(link="https://shop.example/itemid-7"),
                                 run["picks"].update({target: {"n": 1} for target in ("a1.milk", "a1.eggs", "b1.milk", "b1.eggs", "b1.rice")})))
        self.solve()
        said = self.cart(plan=2)   # the plan at Alpha, a platform whose carts the tool does not write
        self.assertIn("! not put in a cart: this tool writes no Alpha cart. To add by hand:", said)
        self.assertIn("1 × Chocolate milk 200ml  https://shop.example/itemid-7", said)
        said = self.cart(plan=1)
        self.assertIn("! not put in a cart: Wolt refused a request made for your account, so the cart was not filled and your account is left alone. To add by hand:", said)
        cli.save_accounts({})
        self.assertIn("! not put in a cart: Beta is not signed in. To add by hand:", self.cart(plan=1))

    def test_a_run_kept_by_another_version_is_gathered_afresh(self):
        self.change(lambda run: run.update(shape=1))
        with self.assertRaises(SystemExit) as refusal:
            self.solve()
        self.assertIn("Gather afresh", str(refusal.exception))

    def test_dropping_the_only_candidate_makes_the_item_missing_there(self):
        quiet(cli.pick, picks=["b1.rice=-"])
        report = self.solve()
        self.assertIn("WITHOUT rice", report)
        self.assertIn("rice: no open store in the run offers it", report)

    def test_pick_refuses_what_it_cannot_use(self):
        for bad in ("a1.milk=7", "a1.milk=1xabc", "a1.milk=1x0", "a1.rice=1", "z9.milk=1"):
            with self.subTest(pick=bad), self.assertRaises(SystemExit):
                quiet(cli.pick, picks=[bad])

    def test_dropped_store_leaves_the_run_with_its_picks(self):
        quiet(cli.pick, picks=["a1.milk=2"])
        quiet(cli.drop, refs=["a1"])
        run = cli.load(cli.RUN_FILE, "run")
        self.assertEqual(list(run["stores"]), ["b1"])
        self.assertEqual(run["picks"], {})

    def test_closed_store_is_left_out_and_said_so(self):
        self.change(lambda run: run["stores"]["b1"].update(open=False))
        report = self.solve()
        self.assertIn("left out: b1 Beta is closed", report)
        self.assertNotIn("b1  Beta", report)
        self.assertIn("b1  Beta · Beta · CLOSED (Opens at 09:00)", self.solve(closed=True))

    def test_failed_lookup_is_reported_as_unknown_not_as_absent(self):
        self.change(lambda run: run["stores"]["a1"]["failed"].update(rice="api.example.test/search answered 429"))
        self.assertIn("a1 rice: a lookup failed, so the candidates may be incomplete (api.example.test/search answered 429)", self.solve())
        self.assertIn("?  lookup failed, so unknown", quiet(cli.show, ref="a1", item=None))

    def test_a_store_that_could_not_be_read_is_reported_with_every_report(self):
        self.change(lambda run: run["unread"].update({"alpha:gamma": "api.example.test/store could not be reached (no route)"}))
        for report in (self.solve(), quiet(cli.show, ref=None, item=None)):
            self.assertIn("! alpha:gamma: the store could not be read (api.example.test/store could not be reached (no route))", report)

    def test_threshold_hint_is_printed_when_the_extra_goods_mostly_pay_for_themselves(self):
        self.change(lambda run: run["stores"]["b1"]["offers"].update(rice=[offer("Rice 1kg", 500)]))
        self.assertIn("3.50 more goods here would cut the fees by 3.50", self.solve(max_stores=1, top=1))

    def test_show_marks_the_standing_candidate(self):
        table = quiet(cli.show, ref=None, item=None)
        self.assertIn("*1  Chocolate milk 200ml", table)
        self.assertIn(" 2  Milk 1L", table)
        self.assertIn("-  nothing found", table)
        self.assertIn("List: milk, eggs, rice ×2", table)

    def test_platform_pricing_replaces_the_planning_fees(self):
        priced = {"goods": 2750, "fees": [("Delivery (1 km)", 199), ("Bag", 20)], "offers": []}
        cli.PLATFORMS["beta"] = SimpleNamespace(quote=lambda store, lines, lat, lon: priced)
        report = self.solve(max_stores=1, top=1)
        self.assertIn("goods 27.50 + Delivery (1 km) 1.99 + Bag 0.20 = 29.69  (priced by Beta)", report)
        self.assertIn("1. 29.69 in 1 order", report)

    def test_offers_the_platform_applies_to_the_goods_show_as_a_line(self):
        priced = {"goods": 2350, "fees": [("Delivery (1 km)", 199)], "offers": ["Buy 2 get 25% off"]}
        cli.PLATFORMS["beta"] = SimpleNamespace(quote=lambda store, lines, lat, lon: priced)
        self.assertIn("goods 27.50 − Offers: Buy 2 get 25% off 4.00 + Delivery (1 km) 1.99 = 25.49  (priced by Beta)", self.solve(max_stores=1, top=1))

    def test_failed_platform_pricing_keeps_the_planning_fees_and_says_so(self):
        def refuse(store, lines, lat, lon):
            raise RuntimeError("api.example.test/checkout answered 503")
        cli.PLATFORMS["beta"] = SimpleNamespace(quote=refuse)
        report = self.solve(max_stores=1, top=1)
        self.assertIn("! Beta did not price this basket (api.example.test/checkout answered 503)", report)
        self.assertIn("1. about 30.00 in 1 order", report)

    def test_estimated_and_partial_fees_mark_the_total(self):
        self.change(lambda run: run["stores"]["b1"].update(caveat="built from published parameters"))
        self.assertIn("1. about 30.00 in 1 order", self.solve(max_stores=1, top=1))
        self.change(lambda run: run["stores"]["b1"].update(caveat="delivery price only", partial=True))
        report = self.solve(max_stores=1, top=1)
        self.assertIn("at least 30.00 in 1 order", report)
        self.assertIn("(delivery price only)", report)

    def test_the_best_plan_with_every_fee_known_is_shown_beside_cheaper_looking_ones(self):
        def hide_fees(run):
            run["stores"]["b1"].update(caveat="delivery price only", partial=True)
            run["stores"]["b1"]["fees"] = run["stores"]["b1"]["fees"][:1]
            run["stores"]["a1"]["offers"]["rice"] = [offer("Rice 1kg", 1000)]
        self.change(hide_fees)
        report = self.solve(top=1)
        self.assertIn("1. at least 30.00 in 1 order, everything covered  [best single order]", report)
        self.assertIn("2. about 31.50 in 1 order, everything covered  [best with every fee known]", report)


def shop(shelves, broken=(), closed=()):
    """A platform with fixed shelves: {store: {query: [(name, price), ...]}}. A store named in `broken` fails its first read. `searched` lists the wordings searched across stores."""
    broken, asked = set(broken), []

    def discover(query, lat, lon, food):
        asked.append(query)
        return [{"store": key, "name": key.title(), "kind": "grocery", "open": None, "product": name, "price": price}
                for key, shelf in shelves.items() for name, price in shelf.get(query, [])]

    def read(key, lat, lon):
        if key in broken:
            broken.remove(key)
            raise RuntimeError("shop.example.test/store could not be reached (no route)")
        record = store("shop", key.title(), {}, open=key not in closed)
        return {field: value for field, value in record.items() if field not in ("platform", "key", "offers", "failed")}

    def shelf(record, query, lat, lon):
        if query == "broken-query":
            raise RuntimeError("shop.example.test/search answered 429")
        return [offer(name, price) for name, price in shelves[record["key"]].get(query, [])]

    return SimpleNamespace(discover=discover, store=read, shelf=shelf, searched=asked)


class Gather(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cli.RUN_FILE = Path(folder.name) / "run.json"
        cli.POINT_FILE = Path(folder.name) / "point.json"
        cli.save(cli.POINT_FILE, {"lat": 41.69, "lon": 44.8, "label": "home"})
        cli.ACCOUNTS_FILE = Path(folder.name) / "accounts.json"  # no one is signed in, and the shopper's own file is left alone
        self.shelves = {
            "full": {"milk": [("Milk 1L", 550)], "eggs": [("Eggs 10", 600)], "kvertskhi": [("Eggs 15", 850)]},
            "half": {"milk": [("Milk 1L", 500)]},
            "pharmacy": {"paracetamol": [("Paracetamol", 420)]},
        }
        cli.PLATFORMS = {"shop": shop(self.shelves)}

    def gather(self, *wants, **options):
        defaults = {"want": list(wants), "food": False, "store": [], "per_platform": 1, "platform": None, "closed": False, "add": False, "signed_in": False}
        report = quiet(cli.gather, **{**defaults, **options})
        return report, cli.load(cli.RUN_FILE, "run")

    def refused(self, *wants, **options):
        """A gather that stops before gathering: (what it printed, what it stopped with)."""
        defaults = {"want": list(wants), "food": False, "store": [], "per_platform": 1, "platform": None, "closed": False, "add": False, "signed_in": None}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stopped:
            cli.gather(SimpleNamespace(**{**defaults, **options}))
        return out.getvalue(), str(stopped.exception)

    def stores(self, run):
        return {ref: record["key"] for ref, record in run["stores"].items()}

    def test_the_store_matching_most_of_the_list_is_read_and_the_next_is_named(self):
        report, run = self.gather("milk", "eggs")
        self.assertEqual(self.stores(run), {"s1": "full"})
        self.assertEqual([o["name"] for o in run["stores"]["s1"]["offers"]["eggs"]], ["Eggs 10"])
        self.assertIn("shop also matched: shop:half Half (1/2)", report)

    def test_an_item_the_chosen_stores_lack_brings_in_a_store_that_has_it(self):
        _, run = self.gather("milk", "eggs", "paracetamol")
        self.assertEqual(self.stores(run), {"s1": "full", "s2": "pharmacy"})

    def test_a_closed_store_is_passed_over_for_the_next_in_the_ranking(self):
        cli.PLATFORMS = {"shop": shop(self.shelves, closed=["full"])}
        report, run = self.gather("milk", "eggs")
        self.assertEqual(self.stores(run), {"s1": "half"})
        self.assertIn("! shop: Full is closed (Opens at 09:00) and was passed over", report)
        _, run = self.gather("milk", "eggs", closed=True)
        self.assertEqual(self.stores(run), {"s1": "full"})

    def test_a_run_is_not_gathered_until_the_shopper_has_chosen_how_it_is_made(self):
        searched = []
        searches = shop(self.shelves)
        cli.PLATFORMS = {"shop": SimpleNamespace(discover=lambda *call: searched.append(call) or searches.discover(*call), store=searches.store, shelf=searches.shelf)}
        said, stopped = self.refused("milk")
        self.assertIn("Put this choice to the shopper, then run gather again with --signed-in or --signed-out.", stopped)
        self.assertIn("No platform is signed in, so this request can only be run signed out (--signed-out).", said)
        self.assertIn("a membership's discount is not in it, and no cart is filled", said)
        _, stopped = self.refused("milk", signed_in=True)
        self.assertIn("No platform is signed in, so this run cannot be made signed in.", stopped)
        self.assertEqual(searched, [])

    def test_a_signed_in_shopper_is_told_what_each_way_changes(self):
        cli.save_accounts({"shop": {"token": "t", "via": "a browser window"}, "other": {"token": "t", "via": "the terminal"}})
        searches = shop(self.shelves)
        cli.PLATFORMS = {"shop": SimpleNamespace(discover=searches.discover, store=searches.store, shelf=searches.shelf, quote=None), "other": SimpleNamespace(discover=lambda *call: [])}
        said, _ = self.refused("milk")
        self.assertIn("Signed in to Shop (through a browser window) and Other (through the terminal). The shopper chooses how this request is run:", said)
        self.assertIn("--signed-in   Shop prices each basket as their account pays, membership and personal offers included.", said)
        self.assertIn("--signed-out  nothing is asked in their name. Every total is a non-member's, so a membership's discount is not in it.", said)
        self.assertIn("no cart is filled in either", said)
        report, run = self.gather("milk", signed_in=True)
        self.assertTrue(run["signed_in"])
        self.assertIn("for home, signed in (stores)", report)
        _, run = self.gather("eggs", add=True, signed_in=None)  # more of the same run is gathered the way the run was chosen
        self.assertTrue(run["signed_in"])

    def test_at_a_terminal_the_tool_asks_the_person_itself(self):
        with mock.patch.object(cli.sys.stdin, "isatty", lambda: True, create=True), mock.patch("builtins.input", lambda prompt: "out"):
            report, run = self.gather("milk", signed_in=None)
        self.assertFalse(run["signed_in"])
        self.assertIn("for home, signed out (stores)", report)

    def test_what_each_store_matched_is_kept_with_the_run(self):
        _, run = self.gather("milk", "paracetamol")
        self.assertEqual(run["matches"]["shop"]["milk"], {"full": {"name": "Full", "kind": "grocery", "products": [["Milk 1L", 550]]},
                                                          "half": {"name": "Half", "kind": "grocery", "products": [["Milk 1L", 500]]}})
        self.assertEqual(list(run["matches"]["shop"]["paracetamol"]), ["pharmacy"])
        said = quiet(cli.matches, key="milk")
        self.assertIn("  shop:full  Full (grocery): Milk 1L 5.50", said)   # not read into the run, and named as --store takes it
        self.assertIn("  s2  Half (grocery): Milk 1L 5.00", said)

    def test_a_store_s_matches_listed_by_the_search_are_its_candidates_and_the_store_is_not_asked_again(self):
        searches, shelved = shop(self.shelves), []

        def discover(query, lat, lon, food):
            return [{**hit, "offer": offer(hit["product"], hit["price"])} for hit in searches.discover(query, lat, lon, food)]

        def shelf(record, query, lat, lon):
            shelved.append((record["key"], query))
            return searches.shelf(record, query, lat, lon)
        cli.PLATFORMS = {"shop": SimpleNamespace(discover=discover, store=searches.store, shelf=shelf)}
        _, run = self.gather("milk", "eggs")
        self.assertEqual([found["name"] for found in run["stores"]["s1"]["offers"]["milk"]], ["Milk 1L"])
        self.assertEqual(shelved, [])
        _, run = self.gather(add=True, store=["shop:pharmacy"])   # a store the searches did not name is asked itself
        self.assertEqual(sorted(shelved), [("pharmacy", "eggs"), ("pharmacy", "milk")])

    def test_a_second_wording_is_searched_across_stores_only_where_the_first_named_too_few(self):
        # Each search is a request to the platform, and the wordings mostly name the same stores.
        self.gather("eggs=eggs|kvertskhi", "milk=milk|rdze", per_platform=1)
        self.assertEqual(sorted(cli.PLATFORMS["shop"].searched), ["eggs", "milk"])
        cli.PLATFORMS = {"shop": shop(self.shelves)}
        self.gather("eggs=eggs|kvertskhi", "milk=milk|rdze", per_platform=2)   # eggs are named at one store only, milk at two
        self.assertEqual(sorted(cli.PLATFORMS["shop"].searched), ["eggs", "kvertskhi", "milk"])

    def test_a_platform_that_is_not_at_this_point_says_so_once(self):
        def nowhere(query, lat, lon, food):
            raise RuntimeError("Elsewhere does not deliver to this point")
        cli.PLATFORMS = {"shop": shop(self.shelves), "elsewhere": SimpleNamespace(discover=nowhere)}
        report, run = self.gather("milk", "eggs")
        self.assertEqual(self.stores(run), {"s1": "full"})
        self.assertEqual([line for line in report.splitlines() if "elsewhere" in line], ["! elsewhere: Elsewhere does not deliver to this point"])

    def test_a_search_that_failed_among_others_that_worked_is_named(self):
        searches = shop(self.shelves)

        def flaky(query, lat, lon, food):
            if query == "eggs":
                raise RuntimeError("shop.example.test/search answered 500")
            return searches.discover(query, lat, lon, food)
        cli.PLATFORMS = {"shop": SimpleNamespace(discover=flaky, store=searches.store, shelf=searches.shelf)}
        report, _ = self.gather("milk", "eggs")
        self.assertIn("! shop: the search across stores for eggs failed (shop.example.test/search answered 500), so where it is sold there is unknown. `gather --add` searches again.", report)
        # A failed search is not "no store matched", and the next add makes it again.
        self.assertIn("Shop: the search for eggs failed (shop.example.test/search answered 500), so where it is sold there is unknown.", quiet(cli.matches, key="eggs"))
        cli.PLATFORMS = {"shop": searches}
        report, run = self.gather(add=True)
        self.assertEqual((searches.searched.count("eggs"), run["unsearched"]), (1, {"shop": {}}))
        self.assertNotIn("search across stores for eggs failed", report)

    def test_fees_are_sampled_around_the_store_s_own_minimum_whatever_the_currency(self):
        forints = store("shop", "Budapest", {}, delivery=79900, minimum=300000)
        self.assertEqual(cli.sample_baskets(forints), [120000, 300000, 600000, 1200000])
        self.assertEqual(cli.sample_baskets(store("shop", "Tbilisi", {})), [1000, 2500, 5000, 10000])
        flat = {"fees": [{"label": "Delivery", "segments": [[0, None, 229, 0]]}]}
        self.assertEqual(cli.sample_baskets(flat), [])
        report, _ = self.gather("milk")
        self.assertIn("fees (Delivery, Small order) by basket: 10.00→17.50  25.00→2.50  50.00→2.50  100.00→2.50", report)

    def test_a_store_whose_read_failed_is_replaced_now_and_read_on_the_next_add(self):
        cli.PLATFORMS = {"shop": shop(self.shelves, broken=["full"])}
        report, run = self.gather("milk", "eggs")
        self.assertEqual(self.stores(run), {"s1": "half"})
        self.assertIn("! shop:full: the store could not be read (shop.example.test/store could not be reached (no route))", report)
        report, run = self.gather(add=True)
        self.assertEqual(self.stores(run), {"s1": "half", "s2": "full"})
        self.assertEqual(run["unread"], {})
        self.assertNotIn("could not be read", report)

    def test_a_store_number_is_never_issued_twice(self):
        self.gather("milk", "eggs", per_platform=2)
        quiet(cli.drop, refs=["s2"])
        _, run = self.gather(add=True, store=["shop:pharmacy"])
        self.assertEqual(self.stores(run), {"s1": "full", "s3": "pharmacy"})

    def test_searching_an_item_afresh_replaces_its_candidates_and_forgets_its_pick(self):
        self.gather("milk", "eggs")
        quiet(cli.pick, picks=["s1.eggs=1x2", "s1.milk=1"])
        _, run = self.gather("eggs=kvertskhi", add=True)
        self.assertEqual([o["name"] for o in run["stores"]["s1"]["offers"]["eggs"]], ["Eggs 15"])
        self.assertEqual(run["picks"], {"s1.milk": {"n": 1}})

    def test_an_item_added_later_is_searched_across_stores_too(self):
        self.gather("milk", "eggs")
        _, run = self.gather("paracetamol", add=True)
        self.assertEqual(self.stores(run), {"s1": "full", "s2": "pharmacy"})

    def test_one_failed_query_among_several_is_kept_as_a_gap(self):
        report, run = self.gather("eggs=eggs|broken-query")
        self.assertEqual([o["name"] for o in run["stores"]["s1"]["offers"]["eggs"]], ["Eggs 10"])
        self.assertIn("! s1 eggs: a lookup failed, so the candidates may be incomplete (shop.example.test/search answered 429)", report)

    def test_adding_keeps_the_time_of_the_first_reading_and_notes_the_later_one(self):
        _, first = self.gather("milk")
        report, run = self.gather("eggs", add=True)
        self.assertEqual(run["at"], first["at"])
        self.assertIn("extended", report.splitlines()[0])

    def test_a_run_is_not_extended_after_the_delivery_point_has_moved(self):
        self.gather("milk")
        cli.save(cli.POINT_FILE, {"lat": 41.72, "lon": 44.78, "label": "office"})
        with self.assertRaises(SystemExit) as refusal:
            self.gather("eggs", add=True)
        self.assertIn("Gather afresh", str(refusal.exception))

    def test_a_misnamed_store_or_platform_is_refused_with_a_message(self):
        for named in (["shop-full"], ["Shop:full"]):
            with self.subTest(store=named), self.assertRaises(SystemExit) as refusal:
                self.gather("milk", store=named)
            self.assertIn("platform:key", str(refusal.exception))


if __name__ == "__main__":
    unittest.main()
