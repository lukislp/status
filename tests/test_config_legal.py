"""The footer's privacy link must open the status page's own section of the lktec.org privacy
policy: the page is served by GitHub Pages, not by Cloudflare like the rest of lktec.org, and only
the #status section describes that."""

import json
import unittest
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / "config.json"


class LegalLinkTests(unittest.TestCase):
    def test_privacy_links_point_at_the_status_section(self):
        site = json.loads(CONFIG.read_text(encoding="utf-8"))["site"]
        self.assertEqual(site["privacy_url"], "https://lktec.org/en/imprint#status")
        self.assertEqual(site["privacy_url_de"], "https://lktec.org/impressum#status")


class StudyAtriumServicesTests(unittest.TestCase):
    """The relay and the Alexa voice bridge are judged by /healthz: status ok, and any region that
    is not ok makes the answer degraded."""

    def test_healthz_checks(self):
        comps = {c["id"]: c for g in json.loads(CONFIG.read_text(encoding="utf-8"))["groups"]
                 for c in g["components"]}
        urls = {"push-relay": "https://push.studyatrium.app/healthz",
                "voice-bridge": "https://voice.studyatrium.app/healthz"}
        for cid, url in urls.items():
            (check,) = comps[cid]["checks"]
            self.assertEqual(check["url"], url)
            self.assertEqual(check["expect_json"], {"status": "ok"})
            self.assertEqual(check["degraded_unless_all_json"], {"regions": "ok"})


if __name__ == "__main__":
    unittest.main()
