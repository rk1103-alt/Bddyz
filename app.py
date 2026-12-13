import json
import hmac
import io
import math
import os
import secrets
import sqlite3
import tempfile
from pathlib import Path
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from flask import Flask, abort, current_app, flash, redirect, render_template, request, session, url_for
from google import genai
from google.genai.errors import APIError
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Arc, Rectangle


# Load environment variables from the script's .env file without an external dependency.
def load_env_file(path):
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


env_path = Path(__file__).resolve().parent / '.env'
load_env_file(env_path)


COUNTIES = (
    "Baringo", "Bomet", "Bungoma", "Busia", "Elgeyo-Marakwet", "Embu",
    "Garissa", "Homa Bay", "Isiolo", "Kajiado", "Kakamega", "Kericho",
    "Kiambu", "Kilifi", "Kirinyaga", "Kisii", "Kisumu", "Kitui",
    "Kwale", "Laikipia", "Lamu", "Machakos", "Makueni", "Mandera",
    "Marsabit", "Meru", "Migori", "Mombasa", "Murang'a", "Nairobi",
    "Nakuru", "Nandi", "Narok", "Nyamira", "Nyandarua", "Nyeri",
    "Samburu", "Siaya", "Taita-Taveta", "Tana River", "Tharaka-Nithi",
    "Trans Nzoia", "Turkana", "Uasin Gishu", "Vihiga", "Wajir", "West Pokot",
)
CHICKEN_TYPES = (
    "Improved kienyeji",
    "Commercial layers",
    "Pure kienyeji",
    "Mixed breeds",
)
HOUSING_SYSTEMS = ("Deep litter", "Free-range", "Semi-intensive")
BASELINE_DIMENSIONS = {
    "length_m": 6,
    "width_m": 4,
    "floor_area_m2": 24,
    "front_wall_height_m": 2.4,
    "back_wall_height_m": 2.1,
}
KENYAN_MATERIALS = {"mabati", "timber", "murram", "wire mesh", "nails"}
PROHIBITED_TERMS = (
    "bedroom", "bathroom", "hvac", "asphalt shingles", "drywall",
    "cement", "concrete", "brick", "glass", "plastic", "pvc", "steel", "tile",
)
PLAN_FIELDS = {
    "flock_summary",
    "dimensions",
    "specifications",
    "boq",
    "tools",
    "construction_steps",
    "budget_note",
}


class PlanValidationError(ValueError):
    """Raised when a generated plan does not meet the app's output contract."""


def create_app(test_config=None):
    test_config = test_config or {}
    app = Flask(
        __name__,
        instance_relative_config=True,
        static_folder=test_config.get("STATIC_FOLDER", "static"),
    )
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY") or os.urandom(32),
        DATABASE_PATH=os.path.join(app.instance_path, "plans.sqlite3"),
        FLOOR_PLAN_DIRECTORY=os.path.join(app.static_folder, "plans"),
        PLAN_GENERATOR=generate_gemini_plan,
    )
    app.config.update(test_config)

    os.makedirs(app.instance_path, exist_ok=True)
    initialize_database(app)

    @app.context_processor
    def inject_csrf_token():
        return {"csrf_token": get_csrf_token}

    @app.get("/")
    def index():
        with connect_database() as database:
            saved_plans = database.execute(
                """
                SELECT id, breed, county, created_at
                FROM plans
                ORDER BY id DESC
                LIMIT 8
                """
            ).fetchall()
        return render_template(
            "index.html",
            counties=COUNTIES,
            chicken_types=CHICKEN_TYPES,
            housing_systems=HOUSING_SYSTEMS,
            form_data={},
            saved_plans=saved_plans,
        )

    @app.post("/generate")
    def generate():
        form_data = request.form.to_dict()
        submitted_token = form_data.get("csrf_token", "")
        expected_token = session.get("_csrf_token", "")
        if not expected_token or not hmac.compare_digest(submitted_token, expected_token):
            flash("Your form session expired. Reload the page and try again.", "error")
            return render_template(
                "index.html",
                counties=COUNTIES,
                chicken_types=CHICKEN_TYPES,
                housing_systems=HOUSING_SYSTEMS,
                form_data=form_data,
                saved_plans=[],
            ), 400
        try:
            plan_request = validate_form(form_data)
            plan = app.config["PLAN_GENERATOR"](plan_request)
            validate_plan(plan, plan_request)
        except ValueError as error:
            flash(str(error), "error")
            return render_template(
                "index.html",
                counties=COUNTIES,
                chicken_types=CHICKEN_TYPES,
                housing_systems=HOUSING_SYSTEMS,
                form_data=form_data,
                saved_plans=[],
            ), 400
        except APIError:
            app.logger.exception("Gemini plan generation failed")
            flash(
                "Gemini could not generate a plan. Check your API key and connection, then try again.",
                "error",
            )
            return render_template(
                "index.html",
                counties=COUNTIES,
                chicken_types=CHICKEN_TYPES,
                housing_systems=HOUSING_SYSTEMS,
                form_data=form_data,
                saved_plans=[],
            ), 502
        except RuntimeError as error:
            flash(str(error), "error")
            return render_template(
                "index.html",
                counties=COUNTIES,
                chicken_types=CHICKEN_TYPES,
                housing_systems=HOUSING_SYSTEMS,
                form_data=form_data,
                saved_plans=[],
            ), 503

        with connect_database() as database:
            cursor = database.execute(
                """
                INSERT INTO plans (breed, county, request_json, plan_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    plan_request["breed"],
                    plan_request["county"],
                    json.dumps(plan_request),
                    json.dumps(plan),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )
            plan_id = cursor.lastrowid
            draw_floor_plan(
                plan["dimensions"],
                Path(app.config["FLOOR_PLAN_DIRECTORY"]) / f"{plan_id}.png",
            )

        return redirect(url_for("show_plan", plan_id=plan_id))

    @app.get("/plans/<int:plan_id>")
    def show_plan(plan_id):
        with connect_database() as database:
            saved_plan = database.execute(
                "SELECT * FROM plans WHERE id = ?", (plan_id,)
            ).fetchone()
        if saved_plan is None:
            abort(404)
        floor_plan_path = Path(app.config["FLOOR_PLAN_DIRECTORY"]) / f"{plan_id}.png"
        if not floor_plan_path.is_file():
            draw_floor_plan(json.loads(saved_plan["plan_json"])["dimensions"], floor_plan_path)
        return render_template(
            "plan.html",
            saved_plan=saved_plan,
            plan=json.loads(saved_plan["plan_json"]),
            plan_request=json.loads(saved_plan["request_json"]),
            floor_plan_url=url_for("static", filename=f"plans/{plan_id}.png"),
        )

    return app


def get_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


def draw_floor_plan(dimensions, output_path):
    length = dimensions["length_m"]
    width = dimensions["width_m"]
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    figure = Figure(figsize=(9, 6), facecolor="#f5f6ef")
    canvas = FigureCanvasAgg(figure)
    axes = figure.add_subplot(1, 1, 1)
    axes.set_facecolor("#f5f6ef")
    axes.add_patch(Rectangle((0, 0), length, width, facecolor="#fff", edgecolor="none"))

    wall_color = "#263c2d"
    mesh_color = "#86a58a"
    door_start = length * 0.12
    door_width = min(0.9, length * 0.18)
    axes.plot((0, door_start), (0, 0), color=wall_color, linewidth=7, solid_capstyle="butt")
    axes.plot((door_start + door_width, length), (0, 0), color=wall_color, linewidth=7, solid_capstyle="butt")
    axes.plot((0, 0), (0, width), color=wall_color, linewidth=7, solid_capstyle="butt")
    axes.plot((length, length), (0, width), color=wall_color, linewidth=7, solid_capstyle="butt")
    axes.plot((0, length), (width, width), color=wall_color, linewidth=7, solid_capstyle="butt")

    vent_depth = min(0.3, width * 0.08)
    for y in (0.18, width - vent_depth - 0.18):
        axes.add_patch(
            Rectangle(
                (door_start + door_width + 0.12, y),
                length - door_start - door_width - 0.3,
                vent_depth,
                facecolor="#e8f0e5",
                edgecolor=mesh_color,
                linewidth=1,
                hatch="///",
            )
        )
    axes.text(
        length * 0.70,
        width - vent_depth / 2 - 0.18,
        "WIRE MESH VENT",
        ha="center",
        va="center",
        fontsize=7,
        color="#45654a",
        weight="bold",
    )

    axes.plot((door_start, door_start), (0, door_width), color="#bd7940", linewidth=2)
    axes.add_patch(
        Arc(
            (door_start, 0),
            2 * door_width,
            2 * door_width,
            theta1=0,
            theta2=90,
            color="#bd7940",
            linewidth=1.2,
            linestyle="--",
        )
    )
    axes.text(door_start + door_width / 2, -0.2, "DOOR", ha="center", va="top", fontsize=8, color="#805a37")

    nest_x = length - min(0.95, length * 0.17)
    nest_y = width * 0.48
    nest_width = min(0.68, length * 0.12)
    nest_height = min(0.45, width * 0.14)
    for row in range(3):
        y = nest_y + row * (nest_height + 0.08)
        axes.add_patch(
            Rectangle(
                (nest_x, y),
                nest_width,
                nest_height,
                facecolor="#f5e9d8",
                edgecolor="#b98753",
                linewidth=1.2,
            )
        )
        axes.text(nest_x + nest_width / 2, y + nest_height / 2, "N", ha="center", va="center", fontsize=8, color="#805a37")
    axes.text(nest_x + nest_width / 2, nest_y - 0.17, "NESTING BOXES", ha="center", va="top", fontsize=7, color="#805a37", weight="bold")

    feeder_width = min(0.3, length * 0.06)
    feeder_height = min(0.9, width * 0.22)
    feeder_x = length * 0.36
    feeder_positions = (width * 0.16, width * 0.63)
    for y in feeder_positions:
        axes.add_patch(
            Rectangle(
                (feeder_x, y),
                feeder_width,
                feeder_height,
                facecolor="#e9eedb",
                edgecolor="#76906b",
                linewidth=1.4,
            )
        )
    axes.text(
        feeder_x + feeder_width / 2,
        (feeder_positions[0] + feeder_height + feeder_positions[1]) / 2,
        "FEEDERS",
        ha="center",
        va="center",
        fontsize=7,
        color="#526a47",
        weight="bold",
    )

    axes.annotate(
        "",
        xy=(length, -0.62),
        xytext=(0, -0.62),
        arrowprops={"arrowstyle": "<->", "color": "#657469", "linewidth": 1},
    )
    axes.text(length / 2, -0.56, f"{length:g} m", ha="center", va="bottom", fontsize=9, color=wall_color, weight="bold")
    axes.annotate(
        "",
        xy=(-0.62, width),
        xytext=(-0.62, 0),
        arrowprops={"arrowstyle": "<->", "color": "#657469", "linewidth": 1},
    )
    axes.text(-0.74, width / 2, f"{width:g} m", ha="right", va="center", rotation=90, fontsize=9, color=wall_color, weight="bold")
    axes.set_xlim(-1.05, length + 0.35)
    axes.set_ylim(-1.0, width + 0.35)
    axes.set_aspect("equal")
    axes.axis("off")
    axes.set_title("CHICKEN HOUSE · TOP-DOWN FLOOR PLAN", loc="left", fontsize=12, color=wall_color, weight="bold", pad=18)

    temporary_path = None
    try:
        image_buffer = io.BytesIO()
        canvas.print_png(image_buffer)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary_file:
            temporary_file.write(image_buffer.getvalue())
            temporary_path = Path(temporary_file.name)
        os.replace(temporary_path, path)
    finally:
        figure.clear()
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


@contextmanager
def connect_database():
    database = sqlite3.connect(current_app.config["DATABASE_PATH"])
    database.row_factory = sqlite3.Row
    try:
        yield database
        database.commit()
    except sqlite3.Error:
        database.rollback()
        raise
    finally:
        database.close()


def initialize_database(app):
    os.makedirs(os.path.dirname(app.config["DATABASE_PATH"]), exist_ok=True)
    with closing(sqlite3.connect(app.config["DATABASE_PATH"])) as database:
        database.execute(
            """
            CREATE TABLE IF NOT EXISTS plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                breed TEXT NOT NULL,
                county TEXT NOT NULL,
                request_json TEXT NOT NULL,
                plan_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        database.commit()


def validate_form(form_data):
    breed = form_data.get("breed", "").strip()
    county = form_data.get("county", "").strip()
    chicken_type = form_data.get("chicken_type", "")
    housing_system = form_data.get("housing_system", "")

    if not breed or len(breed) > 80:
        raise ValueError("Enter a breed using 1 to 80 characters.")
    if county not in COUNTIES:
        raise ValueError("Select a county in Kenya.")
    if chicken_type not in CHICKEN_TYPES:
        raise ValueError("Select a valid chicken type.")
    if housing_system not in HOUSING_SYSTEMS:
        raise ValueError("Select a valid housing system.")

    layers = parse_integer(form_data.get("layers", ""), "Number of layers", 1, 10000)
    roosters = parse_integer(form_data.get("roosters", ""), "Number of roosters", 0, 10000)
    try:
        budget = Decimal(form_data.get("budget_kes", "").strip())
    except (InvalidOperation, AttributeError):
        raise ValueError("Enter a valid budget in KES.") from None
    if not budget.is_finite() or budget < 0 or budget > Decimal("100000000"):
        raise ValueError("Budget must be between KES 0 and KES 100,000,000.")

    return {
        "breed": breed,
        "layers": layers,
        "roosters": roosters,
        "county": county,
        "chicken_type": chicken_type,
        "budget_kes": float(budget),
        "housing_system": housing_system,
    }


def parse_integer(value, label, minimum, maximum):
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        raise ValueError(f"{label} must be a whole number.") from None
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{label} must be between {minimum:,} and {maximum:,}.")
    return parsed


def generate_gemini_plan(plan_request):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Add your Gemini API key to the environment and try again."
        )

    prompt = f"""
You are an assistant for small-scale poultry farmers in Kenya. Generate a practical
CHICKEN HOUSE plan, not a human residence. Use the user's inputs below.

Non-negotiable house dimensions: length 6 m, width 4 m, floor area 24 m²,
front wall 2.4 m high, back wall 2.1 m high. Keep these exact values.
Use only these construction materials for the house: mabati, timber, murram,
wire mesh, and nails. Include a separate tools and equipment list for both
construction (such as a hammer, saw, shovel, and tape measure) and ongoing
maintenance (such as feeders, drinkers, egg trays, and a wheelbarrow).
Estimate realistic prices for the Kenyan market and give all prices in Kenyan
Shillings (KES).
Do not include or mention bedrooms, bathrooms, HVAC, asphalt shingles, drywall,
cement, concrete, bricks, glass, plastic, PVC, steel, or tiles.
Consider the flock size and housing system when explaining whether this baseline
house is suitable; do not change its dimensions. Be clear about budget limitations.
Do not invent extra materials.

Return one JSON object only, with exactly these top-level fields:
{{
  "flock_summary": {{
    "breed": "string",
    "chicken_type": "string",
    "layers": 0,
    "roosters": 0,
    "total_birds": 0,
    "county": "string"
  }},
  "dimensions": {{
    "length_m": 6,
    "width_m": 4,
    "floor_area_m2": 24,
    "front_wall_height_m": 2.4,
    "back_wall_height_m": 2.1
  }},
  "specifications": ["string"],
  "boq": [
    {{
      "material": "mabati|timber|murram|wire mesh|nails",
      "description": "string",
      "quantity": 0,
      "unit": "string",
      "unit_cost_kes": 0,
      "total_cost_kes": 0
    }}
  ],
  "tools": [
    {{
      "tool_name": "string",
      "estimated_price_kes": 0,
      "purpose": "short string"
    }}
  ],
  "construction_steps": ["string"],
  "budget_note": "string"
}}
The flock summary must exactly match the user's inputs. Quantity times unit cost
must equal each BOQ line total. The BOQ should contain realistic local quantities
and KES estimates, not guaranteed supplier quotes.

User inputs:
{json.dumps(plan_request, ensure_ascii=False)}
"""
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    if not response.text:
        raise PlanValidationError("Gemini returned an empty plan. Please try again.")
    try:
        return json.loads(response.text)
    except json.JSONDecodeError as error:
        raise PlanValidationError("Gemini returned invalid JSON. Please try again.") from error


def validate_plan(plan, plan_request):
    if not isinstance(plan, dict) or set(plan) != PLAN_FIELDS:
        raise PlanValidationError("The generated plan is missing required sections. Please try again.")

    flock = plan["flock_summary"]
    expected_flock = {
        "breed": plan_request["breed"],
        "chicken_type": plan_request["chicken_type"],
        "layers": plan_request["layers"],
        "roosters": plan_request["roosters"],
        "total_birds": plan_request["layers"] + plan_request["roosters"],
        "county": plan_request["county"],
    }
    if not isinstance(flock, dict) or any(flock.get(key) != value for key, value in expected_flock.items()):
        raise PlanValidationError("The generated flock summary does not match your inputs. Please try again.")

    dimensions = plan["dimensions"]
    if not isinstance(dimensions, dict) or any(
        not is_number(dimensions.get(key)) or not math.isclose(dimensions[key], value)
        for key, value in BASELINE_DIMENSIONS.items()
    ):
        raise PlanValidationError("The generated dimensions did not match the required 6 m by 4 m baseline.")

    if (
        not isinstance(plan["specifications"], list)
        or not plan["specifications"]
        or not all(isinstance(item, str) and item.strip() for item in plan["specifications"])
    ):
        raise PlanValidationError("The generated plan has no house specifications. Please try again.")
    if not isinstance(plan["construction_steps"], list) or not plan["construction_steps"]:
        raise PlanValidationError("The generated plan has no construction steps. Please try again.")
    if not all(isinstance(step, str) and step.strip() for step in plan["construction_steps"]):
        raise PlanValidationError("The generated construction steps are incomplete. Please try again.")
    if not isinstance(plan["budget_note"], str) or not plan["budget_note"].strip():
        raise PlanValidationError("The generated plan has no budget note. Please try again.")

    tools = plan["tools"]
    if not isinstance(tools, list) or not tools:
        raise PlanValidationError("The generated plan has no tools and equipment list. Please try again.")
    for item in tools:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("tool_name"), str)
            or not item["tool_name"].strip()
            or not isinstance(item.get("purpose"), str)
            or not item["purpose"].strip()
            or not is_number(item.get("estimated_price_kes"))
            or item["estimated_price_kes"] < 0
        ):
            raise PlanValidationError("A tools and equipment entry is invalid. Please try again.")

    boq = plan["boq"]
    if not isinstance(boq, list) or not boq:
        raise PlanValidationError("The generated plan has no bill of quantities. Please try again.")
    total_cost = 0.0
    for item in boq:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("material"), str)
            or item["material"] not in KENYAN_MATERIALS
        ):
            raise PlanValidationError("The bill of quantities used an unapproved material. Please try again.")
        if not all(is_number(item.get(key)) for key in ("quantity", "unit_cost_kes", "total_cost_kes")):
            raise PlanValidationError("A bill of quantities cost is invalid. Please try again.")
        quantity = item["quantity"]
        unit_cost = item["unit_cost_kes"]
        line_total = item["total_cost_kes"]
        if quantity <= 0 or unit_cost < 0 or line_total < 0:
            raise PlanValidationError("A bill of quantities amount is invalid. Please try again.")
        if not math.isclose(quantity * unit_cost, line_total, abs_tol=0.01):
            raise PlanValidationError("A bill of quantities line total does not add up. Please try again.")
        if not isinstance(item.get("unit"), str) or not isinstance(item.get("description"), str):
            raise PlanValidationError("A bill of quantities entry is incomplete. Please try again.")
        total_cost += line_total

    generated_text = json.dumps(plan, ensure_ascii=False).casefold()
    if any(term in generated_text for term in PROHIBITED_TERMS):
        raise PlanValidationError("The generated plan included non-poultry building details. Please try again.")

    plan["estimated_total_kes"] = round(total_cost, 2)


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


app = create_app()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
