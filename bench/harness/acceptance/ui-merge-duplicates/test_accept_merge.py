"""Held by the benchmark, never shown to the agent: run on the pull request's head, in a browser."""
from ._browser import BrowserCase


class AcceptMergeDuplicates(BrowserCase):
    def test_the_same_item_in_other_capitals_or_spacing_is_one_row(self):
        self.add("milk", 2)
        self.add("  MILK ", 1)
        self.add("Milk", 1)
        self.assertEqual(self.rows(), [("milk", 4, False)])
        self.assertEqual(self.remaining(), "1 left")

    def test_inner_spaces_and_other_items(self):
        self.add("Oat milk", 1)
        self.add("Bread", 1)
        self.add("oat   MILK", 2)
        self.assertEqual(self.rows(), [("Oat milk", 3, False), ("Bread", 1, False)])

    def test_a_bought_item_added_again_is_to_buy_again(self):
        self.add("Eggs", 6)
        self.add("Tea", 1)
        self.tick("Eggs")
        self.assertEqual(self.remaining(), "1 left")
        self.add("eggs", 6)
        self.assertEqual(self.rows(), [("Eggs", 12, False), ("Tea", 1, False)])
        self.assertEqual(self.remaining(), "2 left")

    def test_the_list_survives_a_reload(self):
        self.add("Rice", 1)
        self.add("rice", 1)
        self.page.reload()
        self.page.wait_for_selector("#list li")
        self.assertEqual(self.rows(), [("Rice", 2, False)])
