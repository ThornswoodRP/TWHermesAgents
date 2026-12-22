"""own_change.same_change: a pull request's change to a file is the one Patrick
passed only when the new head is main's new file with exactly that change made
to it. Each case names the four texts: the old base and the head he
authorized, then the new base and the new head."""

import itertools
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401  (puts src on the path)
from thornswood_brokers.own_change import edits, lines, same_change

BASE = "".join(f"line {i}\n" for i in range(1, 13))


def diff(old: bytes, new: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as d:
        a, b = Path(d, "a"), Path(d, "b")
        a.write_bytes(old)
        b.write_bytes(new)
        return subprocess.run(["git", "diff", "--no-index", "-U0", "--inter-hunk-context=0", "--text", "--no-color",
                               str(a), str(b)], capture_output=True, check=False).stdout


def same(a0, a1, b0, b1) -> bool:
    return same_change(*(t if isinstance(t, bytes) else t.encode() for t in (a0, a1, b0, b1)), diff)


def put(text: str, after: int, new: str) -> str:
    """text with new put after its line number after."""
    ls = text.splitlines(True)
    return "".join(ls[:after]) + new + "".join(ls[after:])


class Carries(unittest.TestCase):
    def test_main_changing_other_lines_of_the_file(self):
        passed = BASE.replace("line 6\n", "line six\n")
        main = put(BASE.replace("line 11\n", "line eleven\n"), 1, "new at the top\n")
        self.assertTrue(same(BASE, passed, main, main.replace("line 6\n", "line six\n")))

    def test_both_adding_at_the_same_place_in_either_order(self):
        """Two pull requests adding a step at the end of one list: git calls
        it a conflict, and the thread keeps both."""
        main = put(BASE, 5, "main's\n")
        for both in ("main's\nmine\n", "mine\nmain's\n"):
            with self.subTest(both):
                self.assertTrue(same(BASE, put(BASE, 5, "mine\n"), main, put(BASE, 5, both)))

    def test_main_changing_the_line_beside(self):
        """Thornswood #8944: main edited the line under the one it edits."""
        passed = BASE.replace("line 6\n", "mine 6\n")
        main = BASE.replace("line 7\n", "main 7\n")
        self.assertTrue(same(BASE, passed, main, main.replace("line 6\n", "mine 6\n")))
        main = BASE.replace("line 5\n", "main 5\n")
        self.assertTrue(same(BASE, passed, main, main.replace("line 6\n", "mine 6\n")))

    def test_a_deletion_and_a_file_with_no_last_newline(self):
        old = BASE + "end"
        passed = old.replace("line 3\n", "")
        main = put(old, 9, "main's\n")
        self.assertTrue(same(old, passed, main, main.replace("line 3\n", "")))


class AsksAgain(unittest.TestCase):
    PASSED = put(BASE, 5, "mine one\nmine two\n")
    MAIN = put(BASE, 9, "main's\n")

    def test_one_byte_of_its_own_line_changed(self):
        for text in ("mine one\nmine twO\n", "mine one\nmine two \n", "mine one\nmine two\r\n"):
            with self.subTest(text):
                self.assertFalse(same(BASE, self.PASSED, self.MAIN, put(self.MAIN, 5, text)))

    def test_a_line_added_dropped_or_reordered(self):
        for text in ("mine one\nmine two\nmine three\n", "mine one\n", "", "mine two\nmine one\n"):
            with self.subTest(text):
                self.assertFalse(same(BASE, self.PASSED, self.MAIN, put(self.MAIN, 5, text)))

    def test_a_change_far_from_its_own_lines(self):
        head = put(self.MAIN, 5, "mine one\nmine two\n")
        self.assertTrue(same(BASE, self.PASSED, self.MAIN, head))
        self.assertFalse(same(BASE, self.PASSED, self.MAIN, head + "slipped in\n"))
        self.assertFalse(same(BASE, self.PASSED, self.MAIN, "slipped in\n" + head))
        self.assertFalse(same(BASE, self.PASSED, self.MAIN, head.replace("main's\n", "")), "undoes main's line")
        self.assertFalse(same(BASE, self.PASSED, self.MAIN, head.replace("line 12\n", "")))

    def test_the_same_lines_somewhere_else(self):
        for after in (0, 4, 6, 9, 10, 13):
            with self.subTest(after):
                self.assertFalse(same(BASE, self.PASSED, self.MAIN, put(self.MAIN, after, "mine one\nmine two\n")))

    def test_its_lines_between_main_s(self):
        main = put(BASE, 5, "main a\nmain b\n")
        self.assertFalse(same(BASE, self.PASSED, main, put(BASE, 5, "main a\nmine one\nmine two\nmain b\n")))

    def test_main_changing_the_very_line_it_changes(self):
        passed = BASE.replace("line 6\n", "mine 6\n")
        for main in (BASE.replace("line 6\n", "main 6\n"), BASE.replace("line 6\n", "")):
            for head in (main.replace("main 6\n", "mine 6\n"), put(main, 5, "mine 6\n"), passed, main):
                with self.subTest(main=main, head=head):
                    self.assertFalse(same(BASE, passed, main, head))

    def test_main_moved_and_the_head_undoes_it(self):
        """The head he authorized, pushed again over a main that moved: it now
        takes main's new line out, which he never passed."""
        self.assertFalse(same(BASE, self.PASSED, self.MAIN, self.PASSED))

    def test_a_replaced_line_never_lands_before_main_s_addition(self):
        passed = BASE.replace("line 6\n", "mine 6\n")
        main = put(BASE, 5, "main's\n")
        self.assertTrue(same(BASE, passed, main, main.replace("line 6\n", "mine 6\n")))
        self.assertFalse(same(BASE, passed, main, put(passed, 6, "main's\n")))


class Exact(unittest.TestCase):
    def test_a_diff_that_does_not_make_the_new_text_is_not_used(self):
        a, b = lines(b"a\nb\nc\n"), lines(b"a\nX\nc\n")
        self.assertEqual(edits(b"@@ -2 +2 @@\n-b\n+X\n", a, b), [(1, 2, 1, 2)])
        self.assertIsNone(edits(b"", a, b))
        self.assertIsNone(edits(b"@@ -1 +1 @@\n-b\n+X\n", a, b))
        self.assertIsNone(edits(b"Binary files a and b differ\n", a, b))

    def test_only_the_replayed_text_passes(self):
        """Over random small files: git's own clean merge of the head he
        authorized onto the new main is always the same change where neither
        side touched the other's lines, and one changed line in it never is."""
        rnd = random.Random(9695)
        carried = 0
        for n in range(15):
            old = [f"{n}.{i}\n" for i in range(30)]
            mine, main = list(old), list(old)
            for side, spots in ((mine, (3, 13, 23)), (main, (8, 18, 28))):
                for at in reversed(spots):
                    act = rnd.randrange(3)
                    new = [f"{'mine' if side is mine else 'main'} {at}.{k}\n" for k in range(rnd.randrange(1, 4))]
                    side[at:at + (act > 0)] = new if act < 2 else []
            with tempfile.TemporaryDirectory() as d:
                for name, t in (("main", main), ("old", old), ("mine", mine)):
                    Path(d, name).write_bytes("".join(t).encode())
                r = subprocess.run(["git", "merge-file", "-p", "main", "old", "mine"], cwd=d, capture_output=True,
                                   check=False)
            self.assertEqual(r.returncode, 0)
            texts = ["".join(t) for t in (old, mine, main)]
            self.assertTrue(same(*texts, r.stdout))
            carried += 1
            got = lines(r.stdout)
            at = rnd.randrange(len(got))
            self.assertFalse(same(*texts, b"".join(got[:at] + [b"else\n"] + got[at + 1:])))
            self.assertFalse(same(*texts, b"".join(got[:at] + got[at + 1:])))
        self.assertEqual(carried, 15)

    def test_every_order_of_two_additions_is_whole_or_refused(self):
        main = put(BASE, 5, "A\nB\n")
        whole = {("A", "B", "c", "d"), ("c", "d", "A", "B")}
        for order in itertools.permutations(("A", "B", "c", "d")):
            head = put(BASE, 5, "".join(f"{x}\n" for x in order))
            self.assertEqual(same(BASE, put(BASE, 5, "c\nd\n"), main, head), order in whole, order)


if __name__ == "__main__":
    unittest.main()
