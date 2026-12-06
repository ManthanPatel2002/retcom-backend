-- Least-privilege role for the Financial Advisor agents (run by deploy/db-roles.sh; idempotent).
SELECT format('CREATE ROLE advisor_agent LOGIN PASSWORD %L', :'pw')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'advisor_agent') \gexec
ALTER ROLE advisor_agent PASSWORD :'pw';
ALTER ROLE advisor_agent SET statement_timeout = '120s';
GRANT CONNECT ON DATABASE retcom TO advisor_agent;
GRANT USAGE ON SCHEMA advisor, md, news TO advisor_agent;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA advisor TO advisor_agent;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA advisor TO advisor_agent;
GRANT SELECT ON ALL TABLES IN SCHEMA md, news TO advisor_agent;
ALTER DEFAULT PRIVILEGES FOR ROLE retcom IN SCHEMA advisor GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO advisor_agent;
ALTER DEFAULT PRIVILEGES FOR ROLE retcom IN SCHEMA advisor GRANT USAGE, SELECT ON SEQUENCES TO advisor_agent;
ALTER DEFAULT PRIVILEGES FOR ROLE retcom IN SCHEMA md, news GRANT SELECT ON TABLES TO advisor_agent;
