import os
import sqlite3
import tempfile
import unittest
from contextlib import closing

from app import BASELINE_DIMENSIONS, create_app


def sample_plan(plan_request):
    return {
        "flock_summary": {
            "breed": plan_request["breed"],
            "chicken_type": plan_request["chicken_type"],
            "layers": plan_request["layers"],
            "roosters": plan_request["roosters"],
            "total_birds": plan_request["layers"] + plan_request["roosters"],
            "county": plan_request["county"],
        },
        "dimensions": dict(BASELINE_DIMENSIONS),
        "specifications": ["Use timber framing and wire mesh sides."],
        "boq": [
            {
                "material": "mabati",
                "description": "Roof sheets",
                "quantity": 10,
                "unit": "sheets",
                "unit_cost_kes": 1200,
                "total_cost_kes": 12000,
            },
            {
                "material": "timber",
                "description": "Roof and wall framing",
                "quantity": 20,
                "unit": "pieces",
                "unit_cost_kes": 500,
                "total_cost_kes": 10000,
            },
        ],
        "tools": [
            {
                "tool_name": "Hammer",
                "estimated_price_kes": 800,
                "purpose": "Driving nails into timber framing.",
            },
            {
                "tool_name": "Feeder",
                "estimated_price_kes": 1200,
                "purpose": "Dispensing feed to the flock.",
            },
        ],
        "construction_steps": ["Mark out the 6 m by 4 m footprint."],
        "budget_note": "The material estimate is within the entered budget.",
    }


class ChickenHousePlannerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = os.path.join(self.temp_dir.name, "plans.sqlite3")
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": self.database_path,
                "STATIC_FOLDER": os.path.join(self.temp_dir.name, "static"),
                "PLAN_GENERATOR": sample_plan,
            }
        )
        self.client = self.app.test_client()
        self.client.get("/")

    def tearDown(self):
        self.temp_dir.cleanup()

    def valid_form(self):
        with self.client.session_transaction() as session:
            csrf_token = session["_csrf_token"]
        return {
            "csrf_token": csrf_token,
            "breed": "Isa Brown",
            "layers": "80",
            "roosters": "4",
            "county": "Nakuru",
            "chicken_type": "Commercial layers",
            "budget_kes": "85000",
            "housing_system": "Deep litter",
        }

    def count_saved_plans(self):
        with closing(sqlite3.connect(self.database_path)) as database:
            return database.execute("SELECT COUNT(*) FROM plans").fetchone()[0]

    def test_homepage_shows_plan_form(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Chicken House Planner", response.data)
        self.assertIn(b"Number of layers", response.data)

    def test_valid_plan_is_generated_saved_and_displayed(self):
        response = self.client.post("/generate", data=self.valid_form(), follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Estimated materials total", response.data)
        self.assertIn(b"KES 22,000.00", response.data)
        self.assertIn(b"Tools &amp; Equipment", response.data)
        self.assertIn(b"Estimated tools &amp; equipment total", response.data)
        self.assertIn(b"KES 2,000.00", response.data)
        self.assertIn(b"Sample Houses", response.data)
        self.assertIn(b"Deep Litter House with Mabati Roof", response.data)
        self.assertIn(b"Semi-Free-Range with Outdoor Run", response.data)
        self.assertIn(b"/static/samples/deep-litter-house.svg", response.data)
        self.assertIn(b"/static/samples/semi-free-range-outdoor-run.svg", response.data)
        self.assertIn(b"Download Plan as PDF", response.data)
        self.assertIn(b"src=\"/static/plans/1.png\"", response.data)
        image_response = self.client.get("/static/plans/1.png")
        self.assertEqual(image_response.status_code, 200)
        self.assertEqual(image_response.data[:8], b"\x89PNG\r\n\x1a\n")
        image_response.close()
        self.assertEqual(self.count_saved_plans(), 1)

    def test_plan_pdf_download_contains_saved_plan_content_and_floor_plan(self):
        response = self.client.post("/generate", data=self.valid_form())
        self.assertEqual(response.status_code, 302)
        floor_plan_path = os.path.join(self.app.config["FLOOR_PLAN_DIRECTORY"], "1.png")
        os.remove(floor_plan_path)

        response = self.client.get("/plans/1/pdf")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/pdf")
        self.assertIn("attachment; filename=chicken-house-plan-1.pdf", response.headers["Content-Disposition"])
        self.assertTrue(response.data.startswith(b"%PDF-"))
        for expected_text in (
            b"Your Chicken House Plan",
            b"Nakuru",
            b"PROJECT COUNTY",
            b"PROJECT DATE",
            b"Flock Summary",
            b"House Dimensions",
            b"Specifications",
            b"Bill of Quantities",
            b"Roof sheets",
            b"Tools & Equipment",
            b"Floor Plan",
        ):
            self.assertIn(expected_text, response.data)
        self.assertIn(b"/Subtype /Image", response.data)
        self.assertTrue(os.path.isfile(floor_plan_path))

    def test_pdf_download_for_missing_plan_returns_404(self):
        response = self.client.get("/plans/999/pdf")

        self.assertEqual(response.status_code, 404)

    def test_existing_plan_regenerates_missing_floor_plan(self):
        response = self.client.post("/generate", data=self.valid_form())
        self.assertEqual(response.status_code, 302)
        plan_path = os.path.join(self.app.config["FLOOR_PLAN_DIRECTORY"], "1.png")
        os.remove(plan_path)

        response = self.client.get("/plans/1")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(os.path.isfile(plan_path))
        self.assertIn(b"Architectural floor plan", response.data)

    def test_invalid_input_does_not_call_generator_or_save(self):
        response = self.client.post(
            "/generate",
            data={**self.valid_form(), "county": "Not a county"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Select a county in Kenya", response.data)
        self.assertEqual(self.count_saved_plans(), 0)

    def test_missing_csrf_token_does_not_generate_or_save(self):
        form_data = self.valid_form()
        form_data.pop("csrf_token")

        response = self.client.post("/generate", data=form_data)

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"form session expired", response.data)
        self.assertEqual(self.count_saved_plans(), 0)

    def test_non_baseline_dimensions_are_rejected(self):
        def wrong_dimensions(plan_request):
            plan = sample_plan(plan_request)
            plan["dimensions"]["length_m"] = 8
            return plan

        self.app.config["PLAN_GENERATOR"] = wrong_dimensions
        response = self.client.post("/generate", data=self.valid_form())

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"dimensions did not match", response.data)
        self.assertEqual(self.count_saved_plans(), 0)

    def test_invalid_tools_list_is_rejected(self):
        for invalid_tools in (None, [], [{"tool_name": "Hammer", "estimated_price_kes": -1, "purpose": "Nails"}]):
            with self.subTest(invalid_tools=invalid_tools):
                def invalid_plan(plan_request):
                    plan = sample_plan(plan_request)
                    plan["tools"] = invalid_tools
                    return plan

                self.app.config["PLAN_GENERATOR"] = invalid_plan
                response = self.client.post("/generate", data=self.valid_form())

                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.count_saved_plans(), 0)

    def test_plan_with_unapproved_material_is_rejected(self):
        def invalid_plan(plan_request):
            plan = sample_plan(plan_request)
            plan["boq"][0]["material"] = "cement"
            return plan

        app = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": os.path.join(self.temp_dir.name, "invalid.sqlite3"),
                "PLAN_GENERATOR": invalid_plan,
            }
        )
        invalid_client = app.test_client()
        invalid_client.get("/")
        with invalid_client.session_transaction() as session:
            csrf_token = session["_csrf_token"]
        response = invalid_client.post(
            "/generate",
            data={**self.valid_form(), "csrf_token": csrf_token},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"unapproved material", response.data)


if __name__ == "__main__":
    unittest.main()
