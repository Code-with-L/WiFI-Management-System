-- Run once as a superuser after `migrate`:  psql -v fr_pw="$RADIUS_DB_PASSWORD" -v db="$POSTGRES_DB" -f radius_role.sql
CREATE ROLE freeradius LOGIN PASSWORD :'fr_pw';
GRANT CONNECT ON DATABASE :"db" TO freeradius;
GRANT USAGE ON SCHEMA public TO freeradius;
GRANT SELECT ON radius_check_v, radius_reply_v, radgroupcheck, radgroupreply, radusergroup, nas TO freeradius;
-- nasreload is not optional: FreeRADIUS's own stock simultanous-use queries join
-- it in, so without this grant every login's session check errors with
-- "permission denied for table nasreload" and Simultaneous-Use stops working.
GRANT SELECT ON nasreload TO freeradius;
GRANT SELECT, INSERT, UPDATE ON radacct, radpostauth TO freeradius;
-- Views run with their owner's rights, so FreeRADIUS needs no direct access to radcheck/radreply/voucherlimit.

-- Re-run after any `migrate <app> zero`, which drops and recreates these tables
-- along with their grants. Symptom if you forget: "Invalid user (... permission
-- denied for table ...)" in the radius log, or Simultaneous-Use silently
-- accepting a second device.
