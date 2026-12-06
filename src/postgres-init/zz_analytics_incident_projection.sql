-- Sync one fact from the canonical incident. The caller's incident RLS still
-- applies; only the non-login function owner can bypass fact read scoping.
BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wims_analytics_projector') THEN
        CREATE ROLE wims_analytics_projector NOLOGIN NOINHERIT NOSUPERUSER NOBYPASSRLS
            NOCREATEROLE NOCREATEDB NOREPLICATION;
    ELSIF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'wims_analytics_projector'
          AND (rolcanlogin OR rolinherit OR rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
    ) OR EXISTS (
        SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid IN (m.roleid, m.member)
        WHERE r.rolname = 'wims_analytics_projector'
    ) THEN
        RAISE EXCEPTION 'Unexpected privileges for wims_analytics_projector';
    END IF;
END;
$$;

GRANT USAGE ON SCHEMA wims TO wims_analytics_projector;
GRANT EXECUTE ON FUNCTION wims.current_user_role(), wims.current_user_uuid(), wims.current_user_region_id()
    TO wims_analytics_projector;
GRANT SELECT (incident_id, region_id, location, verification_status, is_archived, encoder_id)
    ON wims.fire_incidents TO wims_analytics_projector;
GRANT SELECT (incident_id, notification_dt, alarm_level, general_category, civilian_injured, civilian_deaths,
              firefighter_injured, firefighter_deaths, total_response_time_minutes, estimated_damage_php,
              fire_station_name, city_municipality, province_district)
    ON wims.incident_nonsensitive_details TO wims_analytics_projector;
GRANT SELECT, INSERT, UPDATE, DELETE ON wims.analytics_incident_facts TO wims_analytics_projector;

DROP POLICY IF EXISTS aif_projector ON wims.analytics_incident_facts;
CREATE POLICY aif_projector ON wims.analytics_incident_facts TO wims_analytics_projector
    USING (true) WITH CHECK (true);

CREATE OR REPLACE FUNCTION wims.project_analytics_incident(p_incident_id integer)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET row_security = on
AS $$
DECLARE
    source_visible boolean;
BEGIN
    IF wims.current_user_role() NOT IN ('REGIONAL_ENCODER', 'ENCODER', 'NATIONAL_VALIDATOR', 'NATIONAL_ANALYST', 'SYSTEM_ADMIN') THEN
        RETURN false;
    END IF;

    IF NOT EXISTS (SELECT 1 FROM wims.fire_incidents WHERE incident_id = p_incident_id) THEN
        RETURN false;
    END IF;

    -- Legacy best-effort writers do not lock the source incident. Serialize
    -- fact writers before reading the canonical state used for the mutation;
    -- use a new statement so a waiter observes the previous writer's commit.
    PERFORM pg_advisory_xact_lock(hashtext('wims.analytics.project_incident'), p_incident_id);

    -- No write is authorized by a missing or invisible source. The two
    -- data-changing CTEs target disjoint verification states.
    WITH source AS MATERIALIZED (
        SELECT i.incident_id, i.region_id, i.location,
               i.verification_status = 'VERIFIED' AND NOT i.is_archived AS published,
               d.notification_dt, d.alarm_level, d.general_category,
               COALESCE(d.civilian_injured, 0) AS civilian_injured,
               COALESCE(d.civilian_deaths, 0) AS civilian_deaths,
               COALESCE(d.firefighter_injured, 0) AS firefighter_injured,
               COALESCE(d.firefighter_deaths, 0) AS firefighter_deaths,
               d.total_response_time_minutes, d.estimated_damage_php, d.fire_station_name,
               d.city_municipality AS municipality_name, d.province_district AS province_name
        FROM wims.fire_incidents i
        LEFT JOIN wims.incident_nonsensitive_details d USING (incident_id)
        WHERE i.incident_id = p_incident_id
    ), pruned AS (
        DELETE FROM wims.analytics_incident_facts f USING source s
        WHERE f.incident_id = s.incident_id AND NOT s.published
    ), projected AS (
        INSERT INTO wims.analytics_incident_facts (
            incident_id, region_id, location, notification_dt, notification_date, alarm_level,
            general_category, civilian_injured, civilian_deaths, firefighter_injured, firefighter_deaths,
            total_response_time_minutes, estimated_damage_php, fire_station_name, municipality_name, province_name
        )
        SELECT incident_id, region_id, location, notification_dt, notification_dt::date, alarm_level,
               general_category, civilian_injured, civilian_deaths, firefighter_injured, firefighter_deaths,
               total_response_time_minutes, estimated_damage_php, fire_station_name, municipality_name, province_name
        FROM source WHERE published
        ON CONFLICT (incident_id) DO UPDATE SET
            region_id = EXCLUDED.region_id, location = EXCLUDED.location,
            notification_dt = EXCLUDED.notification_dt, notification_date = EXCLUDED.notification_date,
            alarm_level = EXCLUDED.alarm_level, general_category = EXCLUDED.general_category,
            civilian_injured = EXCLUDED.civilian_injured, civilian_deaths = EXCLUDED.civilian_deaths,
            firefighter_injured = EXCLUDED.firefighter_injured, firefighter_deaths = EXCLUDED.firefighter_deaths,
            total_response_time_minutes = EXCLUDED.total_response_time_minutes,
            estimated_damage_php = EXCLUDED.estimated_damage_php, fire_station_name = EXCLUDED.fire_station_name,
            municipality_name = EXCLUDED.municipality_name, province_name = EXCLUDED.province_name,
            synced_at = now()
    )
    SELECT EXISTS (SELECT 1 FROM source) INTO source_visible;
    RETURN source_visible;
END;
$$;

REVOKE ALL ON FUNCTION wims.project_analytics_incident(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION wims.project_analytics_incident(integer) TO wims_app;
ALTER FUNCTION wims.project_analytics_incident(integer) OWNER TO wims_analytics_projector;

COMMIT;
