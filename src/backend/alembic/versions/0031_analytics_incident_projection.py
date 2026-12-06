"""Keep official incident transitions and their analytics facts in sync.

Revision ID: 0031
Revises: 0030
"""

import os
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    folder = Path(
        os.environ.get("POSTGRES_INIT_DIR") or Path(__file__).resolve().parents[3] / "postgres-init"
    )
    sql = (folder / "zz_analytics_incident_projection.sql").read_text(encoding="utf-8")
    op.execute(
        text("\n".join(line for line in sql.splitlines() if line not in {"BEGIN;", "COMMIT;"}))
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION wims.project_analytics_incident(integer)")
    op.execute("DROP POLICY aif_projector ON wims.analytics_incident_facts")
    op.execute("REVOKE ALL ON wims.analytics_incident_facts FROM wims_analytics_projector")
    op.execute(
        "REVOKE SELECT (incident_id, region_id, location, verification_status, is_archived, encoder_id) ON wims.fire_incidents FROM wims_analytics_projector"
    )
    op.execute("""
        REVOKE SELECT (incident_id, notification_dt, alarm_level, general_category, civilian_injured,
          civilian_deaths, firefighter_injured, firefighter_deaths, total_response_time_minutes,
          estimated_damage_php, fire_station_name, city_municipality, province_district)
        ON wims.incident_nonsensitive_details FROM wims_analytics_projector
    """)
    op.execute("""
        REVOKE EXECUTE ON FUNCTION wims.current_user_role(), wims.current_user_uuid(),
          wims.current_user_region_id() FROM wims_analytics_projector
    """)
    op.execute("REVOKE USAGE ON SCHEMA wims FROM wims_analytics_projector")
