-- Apply only to a new disposable jabuti_fixture database owned by the test.
BEGIN;
REVOKE ALL ON DATABASE jabuti_fixture FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE ROLE pilot_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
    NOREPLICATION NOBYPASSRLS PASSWORD :'reader_secret';
CREATE TABLE public.pilot_inventory (item text PRIMARY KEY, quantity integer NOT NULL);
INSERT INTO public.pilot_inventory VALUES ('nut', 7), ('bolt', 4);
GRANT CONNECT ON DATABASE jabuti_fixture TO pilot_reader;
GRANT USAGE ON SCHEMA public TO pilot_reader;
GRANT SELECT ON public.pilot_inventory TO pilot_reader;
ALTER ROLE pilot_reader SET default_transaction_read_only = on;
COMMIT;
