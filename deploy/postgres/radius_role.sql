-- Run once as a superuser after `migrate`:  psql -v fr_pw="$RADIUS_DB_PASSWORD" -v db="$POSTGRES_DB" -f radius_role.sql
CREATE ROLE freeradius LOGIN PASSWORD :'fr_pw';
GRANT CONNECT ON DATABASE :"db" TO freeradius;
GRANT USAGE ON SCHEMA public TO freeradius;
GRANT SELECT ON radius_check_v, radius_reply_v, radgroupcheck, radgroupreply, radusergroup, nas TO freeradius;
GRANT SELECT, INSERT, UPDATE ON radacct, radpostauth TO freeradius;
-- Views run with their owner's rights, so FreeRADIUS needs no direct access to radcheck/radreply/voucherlimit.
