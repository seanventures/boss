"""Held by the benchmark, never shown to the agent: run on the pull request's head, in a browser."""
import subprocess

from ._browser import ROOT, BrowserCase


class AcceptViews(BrowserCase):
    def _stock(self):
        for name in ("Bread", "Eggs", "Milk"):
            self.add(name, 1)
        self.tick("Eggs")

    def _view(self, label):
        self.page.get_by_role("button", name=label, exact=True).click()

    def _pressed(self):
        return {label: self.page.get_by_role("button", name=label, exact=True)
                .get_attribute("aria-pressed") for label in ("All", "To buy", "Bought")}

    def test_all_is_the_default_and_pressed(self):
        self._stock()
        self.assertEqual([r[0] for r in self.rows()], ["Bread", "Eggs", "Milk"])
        self.assertEqual(self._pressed(), {"All": "true", "To buy": "false", "Bought": "false"})

    def test_to_buy_and_bought(self):
        self._stock()
        self._view("To buy")
        self.assertEqual([r[0] for r in self.rows()], ["Bread", "Milk"])
        self.assertEqual(self._pressed(), {"All": "false", "To buy": "true", "Bought": "false"})
        self.assertEqual(self.remaining(), "2 left")
        self._view("Bought")
        self.assertEqual([r[0] for r in self.rows()], ["Eggs"])
        self.assertEqual(self.remaining(), "2 left", "the counter counts every item to buy")
        self._view("All")
        self.assertEqual(len(self.rows()), 3)

    def test_an_empty_view_says_nothing_here(self):
        self._stock()
        self._view("Bought")
        self.tick("Eggs")
        self.assertEqual(self.rows(), [])
        self.assertTrue(self.page.get_by_text("Nothing here").is_visible())
        self.assertEqual(self.remaining(), "3 left")
        self._view("All")
        self.assertEqual(len(self.rows()), 3)
        self.assertFalse(self.page.get_by_text("Nothing here").is_visible())

    def test_the_rule_lives_in_list_js(self):
        script = ("import { visibleItems } from './src/list.js';"
                  "const items = [{id:1,name:'a',qty:1,bought:true},{id:2,name:'b',qty:1,bought:false}];"
                  "console.log(JSON.stringify([visibleItems(items,'tobuy').map(i=>i.id),"
                  "visibleItems(items,'bought').map(i=>i.id),visibleItems(items,'x').map(i=>i.id)]));")
        done = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "[[2],[1],[1,2]]")
