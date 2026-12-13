"""The downloadable PDF report: every kind of study, Arabic names, access rules and the download itself."""
import io
import os
import tempfile
import unittest

_database_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("TRAFFICLENS_DB", os.path.join(_database_dir.name, "tm_pdf.db"))
os.environ.setdefault("SECRET_KEY", "unit-test-session-secret-that-is-long-enough")
os.environ.setdefault("TRAFFICLENS_OUTSCRAPER_AUTO_POLL", "0")
os.environ.setdefault("TRAFFICLENS_MAINTENANCE", "0")

import pypdf

import app as traffic
from trafficlens.db import db
from trafficlens.services import turning_movement as tm
from trafficlens.services import turning_movement_pdf as pdf
from trafficlens.services import turning_movement_studies as studies

KNOWN = [[20, 100, 300, 30], [25, 10, 80, 15], [250, 22, 12, 90], [70, 18, 8, 5]]
FOUR = {"label": "AM", "inflows": [400, 300, 350, 250], "outflows": [380, 310, 330, 280]}
THREE = {"label": "AM", "inflows": [600, 450, 300], "outflows": [520, 480, 350]}
RIRO = {"label": "AM", "inflows": [sum(r) for r in KNOWN], "outflows": [sum(KNOWN[i][j] for i in range(4)) for j in range(4)],
        "u_turns": [60, 10, 90, 5]}
THREE_GRID = [[1, 2, 3], [2, 1, 3], [2, 3, 1]]
RIRO_GRID = [[1, 2, 3, 1], [2, 1, 3, 2], [3, 1, 1, 2], [3, 2, 1, 1]]


def text_of(data):
    reader = pypdf.PdfReader(io.BytesIO(data))
    return reader, "\n".join(page.extract_text() for page in reader.pages)


class PdfTestCase(unittest.TestCase):
    def setUp(self):
        self.context = traffic.app.app_context()
        self.context.push()
        for table in ("turning_movement_periods", "turning_movement_studies", "audit_log"):
            db().execute(f"DELETE FROM {table}")
        db().execute("DELETE FROM users WHERE email LIKE '%@pdf.test'")
        for name, role in (("Admin", "admin"), ("Alice", "client"), ("Bob", "client")):
            db().execute("INSERT INTO users(name,email,pw,role) VALUES(?,?,?,?)", (name, f"{name.lower()}@pdf.test", "x", role))
        db().commit()
        ids = {r["name"]: r["id"] for r in db().execute("SELECT id,name FROM users WHERE email LIKE '%@pdf.test'")}
        self.admin, self.alice, self.bob = ids["Admin"], ids["Alice"], ids["Bob"]

    def tearDown(self):
        self.context.pop()

    def browser(self, uid, role, name):
        client = traffic.app.test_client()
        with client.session_transaction() as session:
            session.update(uid=uid, role=role, name=name)
        return client


class BuildTests(PdfTestCase):
    def build(self, **study):
        sid = studies.create_study(self.alice, **study)
        return pdf.build_pdf(studies.get_study(sid), "2026-12-06", is_admin=True)

    def test_four_leg_report(self):
        data = self.build(title="Main St", periods=[FOUR, dict(FOUR, label="PM")], study_date="2026-12-01")
        reader, text = text_of(data)
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(len(reader.pages), 2)                    # one page per period
        for word in ("Main St", "AM", "PM", "Count date 2026-12-01", "Turning rates", "U-turn", "Through", "1,300"):
            self.assertIn(word, text)
        self.assertIn("Page 1 of 2", text)

    def test_three_leg_report_has_the_from_to_tables(self):
        _, text = text_of(self.build(title="T", periods=[THREE], turn_classes=THREE_GRID, legs=["East", "West", "Side"],
                                      kind="three_leg"))
        self.assertIn("from leg to leg", text)
        self.assertIn("three-leg intersection", text)
        self.assertNotIn("Through", text.split("Turning movements")[1].split("Turning rates")[0])   # no turn types

    def test_riro_report_has_u_turn_totals_and_spread(self):
        _, text = text_of(self.build(title="Drive", periods=[RIRO], turn_classes=RIRO_GRID, kind="riro"))
        for word in ("U-turn totals used", "standard deviation", "average of 100"):
            self.assertIn(word, text)

    def test_arabic_names_are_embedded_and_shaped(self):
        data = self.build(title="تقاطع النصر", periods=[THREE], turn_classes=THREE_GRID, legs=["الشرق", "الغرب", "جانبي"],
                          kind="three_leg")
        reader, text = text_of(data)
        self.assertIn("تقاطع النصر", reader.metadata.title)          # the title bar of a PDF viewer shows real Arabic
        self.assertTrue(any("TMSans" in str(font) or "DejaVu" in str(font) for page in reader.pages
                            for font in page["/Resources"]["/Font"].values()))
        self.assertTrue(any(ord(c) >= 0xFB50 for c in text), "Arabic letters were not joined into presentation forms")

    def test_every_page_fits_the_page_and_nothing_is_empty(self):
        for study in (dict(title="a", periods=[FOUR]), dict(title="b", periods=[RIRO], turn_classes=RIRO_GRID, kind="riro")):
            reader, _ = text_of(self.build(**study))
            for page in reader.pages:
                self.assertAlmostEqual(float(page.mediabox.width), 595.28, places=0)
                self.assertTrue(page.extract_text().strip())

    def test_the_drawing_agrees_with_the_web_page_on_turn_types(self):
        for f in range(4):
            for t in range(4):
                self.assertEqual(pdf.turn_kind(4, f, t), pdf.STEP_KIND[(t - f) % 4])
        self.assertEqual([pdf.turn_kind(3, 0, t) for t in range(3)], ["u_turn", "through", "left"])
        self.assertEqual([pdf.turn_kind(3, 2, t) for t in range(3)], ["right", "left", "u_turn"])

    def test_a_long_leg_name_still_fits_its_road(self):
        text, size = pdf._fit_name("A very long road name indeed", 62)
        self.assertLessEqual(pdf.pdfmetrics.stringWidth(text, pdf.SANS_BOLD, size), 62)

    def test_shape_leaves_latin_text_alone(self):
        self.assertEqual(pdf.shape("Main St 5th"), "Main St 5th")
        self.assertEqual(pdf.shape(None), "")


class DownloadTests(PdfTestCase):
    def pending_and_approved(self, **study):
        sid = studies.create_study(self.alice, **study)
        return sid

    def test_download_headers_and_access(self):
        sid = self.pending_and_approved(title="Main St 5th!", periods=[FOUR])
        alice, bob, admin = (self.browser(self.alice, "client", "Alice"), self.browser(self.bob, "client", "Bob"),
                             self.browser(self.admin, "admin", "Admin"))
        self.assertEqual(alice.get(f"/turning-movement/{sid}/report.pdf").status_code, 302)     # not released yet
        self.assertEqual(admin.get(f"/turning-movement/{sid}/report.pdf").status_code, 200)     # admin always sees it
        self.assertEqual(admin.post(f"/turning-movement/{sid}/approve", data={"acknowledge": "1"}).status_code, 302)
        response = alice.get(f"/turning-movement/{sid}/report.pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertIn(f'attachment; filename=TM-{sid}-Main-St-5th.pdf', response.headers["Content-Disposition"])
        self.assertTrue(response.data.startswith(b"%PDF"))
        self.assertNotEqual(bob.get(f"/turning-movement/{sid}/report.pdf").status_code, 200)    # someone else's study
        self.assertEqual(self.browser(self.alice, "client", "Alice").get("/turning-movement/999/report.pdf").status_code, 404)

    def test_a_client_copy_has_no_client_row_and_no_hidden_checks(self):
        sid = self.pending_and_approved(title="Unbalanced", periods=[dict(FOUR, outflows=[100, 100, 100, 100])])
        self.browser(self.admin, "admin", "Admin").post(f"/turning-movement/{sid}/approve", data={"acknowledge": "1"})
        _, text = text_of(self.browser(self.alice, "client", "Alice").get(f"/turning-movement/{sid}/report.pdf").data)
        self.assertNotIn("Client Alice", text)
        self.assertNotIn("Check:", text)
        _, admin_text = text_of(self.browser(self.admin, "admin", "Admin").get(f"/turning-movement/{sid}/report.pdf").data)
        self.assertIn("Client Alice", admin_text)

    def test_pages_offer_the_download(self):
        sid = self.pending_and_approved(title="T", periods=[THREE], turn_classes=THREE_GRID, kind="three_leg")
        admin = self.browser(self.admin, "admin", "Admin")
        admin.post(f"/turning-movement/{sid}/approve", data={"acknowledge": "1"})
        alice = self.browser(self.alice, "client", "Alice")
        for page in (f"/turning-movement/{sid}", f"/turning-movement/{sid}/report"):
            self.assertIn(f"/turning-movement/{sid}/report.pdf", alice.get(page).get_data(as_text=True))

    def test_the_client_note_under_the_riro_spread_has_its_number(self):
        sid = self.pending_and_approved(title="R", periods=[RIRO], turn_classes=RIRO_GRID, kind="riro")
        self.browser(self.admin, "admin", "Admin").post(f"/turning-movement/{sid}/approve", data={"acknowledge": "1"})
        body = self.browser(self.alice, "client", "Alice").get(f"/turning-movement/{sid}").get_data(as_text=True)
        self.assertIn("average of 100 of them", body)


if __name__ == "__main__":
    unittest.main()
