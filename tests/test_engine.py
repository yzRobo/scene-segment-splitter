"""Tests for filename parsing, episode lists, detection choices and cut points.
Run all tests with:  python -m unittest discover tests"""

import csv
import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from episode_formatter import EpisodeFormatter  # noqa: E402
from process_videos import APP_DIR, CUT_EXACT, SHIPPED_DEFAULT_LISTS, Segment, VideoProcessor, find_for_show  # noqa: E402


class Engine(VideoProcessor):
    def _get_binary_path(self, name):  # no tools needed for these tests
        return name


def engine(**config):
    return Engine("in", "out", config={"dry_run": True, **config})


def blacks(*pairs):
    return [(a, b, b - a) for a, b in pairs]


class Filenames(unittest.TestCase):
    def test_formats(self):
        parse = engine()._get_episode_info
        for name, want in {
            "Ed, Edd n Eddy - S01E15-16 - Who, What, Where, Ed+ Keeping Up.mp4":
                ("Ed, Edd n Eddy", 1, [15, 16], "Who, What, Where, Ed+ Keeping Up"),
            "Show - S01E15-E16 - A + B.mkv": ("Show", 1, [15, 16], "A + B"),
            "Show - S01E15 - 16 - A + B.mkv": ("Show", 1, [15, 16], "A + B"),
            "Show - S01E01E02 - A + B.mkv": ("Show", 1, [1, 2], "A + B"),
            "Show - S01E01E02E03 - A + B + C.mkv": ("Show", 1, [1, 2, 3], "A + B + C"),
            "Show - S01E01-03 - A + B + C.mkv": ("Show", 1, [1, 2, 3], "A + B + C"),
            "Show - S01E01-S01E02 - A + B.mkv": ("Show", 1, [1, 2], "A + B"),
            "Show S02E03-04.mkv": ("Show", 2, [3, 4], ""),
            "Show 1x05-06 A + B.mkv": ("Show", 1, [5, 6], "A + B"),
            "Show.Name.S01E01E02.Some.Title.1080p.WEB-DL.x264-GRP.mkv":
                ("Show Name", 1, [1, 2], "Some Title"),
            "Show - S01E05 - 99 Red Balloons.mkv": ("Show", 1, [5], "99 Red Balloons"),
            "Show - S01E05 - Title.mkv": ("Show", 1, [5], "Title"),
        }.items():
            with self.subTest(name):
                self.assertEqual(parse(name), want)
        for name in ("holiday video.mp4", "S01E01.mkv", "Movie 1920x1080.mkv"):
            with self.subTest(name):
                self.assertIsNone(parse(name)[0])


class Lists(unittest.TestCase):
    def test_every_bundled_list_is_found_by_show_name(self):
        folder = os.path.join(APP_DIR, "episode_lists")
        for show, stem in {
            "Hey Arnold!": "heyarnold_", "Ed, Edd n Eddy": "ededdneddy", "Rugrats": "rugrats",
            "Codename: Kids Next Door": "codenameworkidsnextdoor",
            "Codename - Kids Next Door": "codenameworkidsnextdoor",
            "The Grim Adventures of Billy & Mandy": "thegrimadventuresofbillymandy",
            "The Grim Adventures of Billy and Mandy": "thegrimadventuresofbillymandy",
            "Powerpuff Girls": "thepowerpuffgirls", "The Powerpuff Girls (1998)": "thepowerpuffgirls",
            "Fairly OddParents": "thefairlyoddparents", "Dexter's Laboratory": "dexterslaboratory",
            "Rocko's Modern Life": "rockosmodernlife", "Phineas and Ferb": "phineasandferb",
            "CatDog": "catdog", "Cow and Chicken": "cowandchicken", "Adventure Time": "adventuretime",
        }.items():
            with self.subTest(show):
                path = find_for_show(show, folder, "_episodes", ".csv")
                self.assertEqual(os.path.basename(path or ""), f"{stem}_episodes.csv")
        for show in ("Doug", "Recess", "The Wild Thornberrys", "Rocket Power", "Hey Dude"):
            with self.subTest(show):
                self.assertIsNone(find_for_show(show, folder, "_episodes", ".csv"))

    def test_bundled_lists_are_consistent(self):
        folder = os.path.join(APP_DIR, "episode_lists")
        for name in sorted(os.listdir(folder)):
            with self.subTest(name), open(os.path.join(folder, name), encoding="utf-8-sig",
                                          newline="") as f:
                rows = [(int(r["SeasonNumber"]), int(r["EpisodeNumber"]), r["EpisodeName"],
                         r["AbbvCombo"]) for r in csv.DictReader(f)]
                seasons = {}
                for season, number, _, code in rows:
                    self.assertEqual(code, f"S{season:02d}E{number:02d}")
                    seasons.setdefault(season, []).append(number)
                for season, numbers in seasons.items():  # no gaps, no repeats
                    self.assertEqual(sorted(numbers), list(range(1, len(numbers) + 1)), season)
                e = engine()
                e._set_episode_list(os.path.join(folder, name))
                for season, number, title, _ in rows:  # each title finds its own number
                    found = e._find_matching_episode(title, season, number)
                    self.assertEqual((found["season"], found["episode"]), (season, number), title)

    def test_default_list_is_the_hey_arnold_list(self):
        paths = ("episode_list.csv", os.path.join("episode_lists", "heyarnold__episodes.csv"))
        texts = []
        for p in paths:
            with open(os.path.join(APP_DIR, p), encoding="utf-8-sig") as f:
                texts.append(f.read())
        self.assertEqual(*texts)
        # A released default list must be known, so it never names other shows.
        digest = hashlib.sha1(texts[0].strip().encode("utf-8")).hexdigest()
        self.assertIn(digest, SHIPPED_DEFAULT_LISTS)

    def test_title_without_its_series_prefix(self):
        e = engine()
        e._use_list_for("Dexter's Laboratory")
        for title in ("Rasslor", "Dial M for Monkey - Rasslor", "Dial M For Monkey Rasslor"):
            self.assertEqual(e._find_matching_episode(title)["episode"], 5, title)

    def test_two_part_episode_uses_the_number(self):
        e = engine()
        e._use_list_for("Cow and Chicken")
        for number in (13, 14):
            found = e._find_matching_episode("The Ugliest Weenie", 1, number)
            self.assertEqual(found["episode"], number)

    def test_unknown_show_never_gets_another_shows_titles(self):
        e = engine()
        e._use_list_for("Doug")
        self.assertIsNone(e._lookup_episode(1, 1, None))
        self.assertIsNone(e._lookup_episode(1, 4, "Field Trip"))

    def test_title_beats_number(self):
        e = engine()
        e._use_list_for("Ed, Edd n Eddy")
        self.assertEqual(e._lookup_episode(1, 5, "Fool On the Ed")["episode"], 17)
        self.assertIsNone(e._lookup_episode(1, 1, "Something Else Entirely"))
        self.assertEqual(e._lookup_episode(1, 1, None)["full_name"], "The Ed-Touchables")

    def test_segments(self):
        e = engine()
        e._use_list_for("Hey Arnold!")
        self.assertEqual(e._split_segments("Arnold & Lila", 1), ["Arnold & Lila"])
        self.assertEqual(e._split_segments("Downtown as Fruits & Eugene's Bike", 1),
                         ["Downtown as Fruits", "Eugene's Bike"])


    def test_doubtful_numbering_is_reported(self):
        e = engine()
        e._use_list_for("Ed, Edd n Eddy")

        def check(numbers, *titles):
            e.results['check_names'].clear()
            e._check_names("f", "Ed, Edd n Eddy", 1, [
                Segment(t, n, e._lookup_episode(1, n, t), []) for t, n in zip(titles, numbers)])
            return " ".join(e.results['check_names'])
        self.assertEqual(check([17, 18], "Fool on the Ed", "A Boy and His Ed"), "")
        self.assertIn("not in episode order", check([19, 20], "Laugh Ed Laugh", "It's Way Ed"))
        self.assertIn("season 1", check([25, 26], "Mission Ed-Possible", "Every Which Way but Ed"))
        self.assertEqual(check([15, 16], "Who, What, Where, Ed!", "Keeping Up with the Eds"), "")
        text = check([15, 16], "Some New Title", "Another New One")
        self.assertIn("not in the episode list", text)
        self.assertIn("used for both", text)


class Formatter(unittest.TestCase):
    def test_pasted_rows(self):
        parse = EpisodeFormatter().parse_episode_line
        for line, want in {
            '14\t2\t"Flea-Bitten Ed"\tSomeone\tMarch 1, 1999': (3, 2, "Flea-Bitten Ed"),
            '5a \u201cTitle\u201d Someone': (3, 5, "Title"),
            "S01E02 - Eugene's Bike": (1, 2, "Eugene's Bike"),
            "2x03 - 24 Hours to Live": (2, 3, "24 Hours to Live"),
            "4. 'Tis the Season": (3, 4, "'Tis the Season"),
        }.items():
            with self.subTest(line):
                info = parse(line, 3)
                self.assertEqual((info["season"], info["episode"], info["title"]), want)


class Detection(unittest.TestCase):
    # Real fades of an Ed, Edd n Eddy file (1369.6s), including the traps:
    # act breaks and the studio logo card after the credits.
    ED = blacks((0, .16), (30.16, 35.28), (39.92, 40.44), (114.52, 115.08), (684.48, 690.16),
                (694.76, 695.24), (1175.24, 1176.36), (1341.08, 1341.84), (1361.24, 1361.6),
                (1366.48, 1369.52))

    def test_credits(self):
        self.assertEqual(engine()._find_credits(self.ED, 1369.6, 0), (1341.08, 1341.84))
        self.assertEqual(engine()._find_credits(self.ED, 1369.6, 30), (1341.08, 1341.84))
        self.assertIsNone(engine(credits_mode="off")._find_credits(self.ED, 1369.6, 28))
        # Nothing plausible: none, unless the length is known.
        none = blacks((684, 690), (1175, 1176))
        self.assertIsNone(engine()._find_credits(none, 1369.6, 0))
        self.assertEqual(engine()._find_credits(none, 1369.6, 30), (1339.6, 1339.6))
        self.assertEqual(engine(credits_mode="fixed")._find_credits(none, 1369.6, 30), (1339.6, 1339.6))

    def test_intro(self):
        self.assertAlmostEqual(engine()._find_intro(self.ED, 0), 30.66)
        self.assertAlmostEqual(engine()._find_intro(self.ED, 32), 30.66)
        self.assertEqual(engine()._find_intro(self.ED, 60), 60)
        self.assertEqual(engine()._find_intro(blacks((400, 402)), 0), 0)
        self.assertEqual(engine(intro_duration=47)._find_intro(self.ED, 47), 47)  # old config
        self.assertEqual(engine(intro_mode="off")._find_intro(self.ED, 30), 0)

    def test_boundary_estimate_excludes_credits(self):
        t = engine()._expected_boundaries(1369.6, 2, 30, 28)
        self.assertAlmostEqual(t[0], 685.8)
        self.assertEqual(engine()._pick_candidate(self.ED, t[0])[0], 684.48)
        self.assertEqual(len(engine()._expected_boundaries(1369.6, 3, 30, 28)), 2)

    def test_start_point(self):
        e = engine()
        self.assertEqual(e._start_point(10, 15, [0, 9, 11, 14, 16]), 11)
        self.assertEqual(e._start_point(10, 15, [0, 8, 18]), 8)
        self.assertEqual(e._start_point(10, 15, [0, 8, 18], early_cost=4), 18)
        self.assertEqual(engine(split_point="After Fade")._start_point(10, 15, [11, 14]), 14)
        self.assertEqual(engine(cut_mode=CUT_EXACT)._start_point(10, 15, [0]), 10)

    def test_segments_are_complete(self):
        e = engine()
        segs = e._build_segments(blacks((400, 404), (800, 804)), 1230, 30, (1200, 1201),
                                 [0, 401, 801, 1200.5], ["A", "B", "C"], [1], 1)
        self.assertEqual([[p[0] for p in s.parts] for s in segs],
                         [["episode", "credits"], ["intro", "episode", "credits"], ["intro", "episode"]])
        self.assertEqual([s.number for s in segs], [1, 2, 3])
        self.assertEqual(segs[1].parts[1], ("episode", 401, 801))

    def test_bad_threshold_is_ignored(self):
        self.assertEqual(engine(black_duration="abc").black_duration, "0.2")
        self.assertEqual(engine(pixel_threshold="0,1").pixel_threshold, "0.1")


if __name__ == "__main__":
    unittest.main()
