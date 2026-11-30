"""Fixed PostgreSQL command shared by the standalone and workflow SQL fixtures."""
import shlex

SQL_QUERY = (
    'SELECT current_database() AS database, current_user AS reader, item, quantity '
    'FROM public.pilot_inventory ORDER BY item COLLATE "C"'
)
CSV_ARGS = ("-X", "-w", "--csv", "-v", "ON_ERROR_STOP=1")
PSQL_ARGS = (*CSV_ARGS, "-U", "pilot_reader", "-d", "jabuti_fixture", "-c", SQL_QUERY)
SQL_COMMAND = shlex.join(("psql", *PSQL_ARGS)) + " > chosen.csv"


REAL_TASK = "local_jabuti_016"
REAL_MODEL = "fixture:sql-real"
REAL_READER = "pilot_reader"
REAL_DATABASE = "jabuti_sql"
REAL_RESOURCES = frozenset({"README.md", "ddl.sql", "dicionario_dados_Jabuti.pdf"})
REAL_QUERY = (
    "SELECT municipio_id, COUNT(*) AS quantidade_mantenedoras FROM public.mantenedora "
    "WHERE municipio_id IS NOT NULL GROUP BY municipio_id HAVING COUNT(*) > 1 "
    "ORDER BY quantidade_mantenedoras DESC, municipio_id ASC"
)
REAL_ARGS = (*CSV_ARGS, "-U", REAL_READER, "-d", REAL_DATABASE, "-c", REAL_QUERY)
REAL_COMMAND = shlex.join(("psql", *REAL_ARGS)) + " > chosen.csv"

# The reader can independently fingerprint precisely the input columns used.
# The restore operator separately attests the cluster identity and archive lineage.
SNAPSHOT_QUERY = (
    "SELECT current_database(), current_user, current_setting('server_version_num'), "
    "encode(sha256(convert_to(COALESCE(string_agg(mantenedora_id::text || ':' || "
    "COALESCE(municipio_id::text, 'NULL'), E'\\n' ORDER BY mantenedora_id, municipio_id), ''), "
    "'UTF8')), 'hex'), "
    "NOT ((SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls "
    "FROM pg_roles WHERE rolname = current_user) "
    "OR EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON m.member = r.oid "
    "WHERE r.rolname = current_user) "
    "OR has_database_privilege(current_database(), 'CREATE,TEMP') "
    "OR has_schema_privilege('public', 'CREATE') "
    "OR has_table_privilege('public.mantenedora', 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')) "
    "FROM public.mantenedora"
)
SNAPSHOT_ARGS = ("-X", "-w", "-At", "-F", "|", "-v", "ON_ERROR_STOP=1",
                 "-U", REAL_READER, "-d", REAL_DATABASE, "-c", SNAPSHOT_QUERY)
