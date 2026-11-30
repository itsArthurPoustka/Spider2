import unittest
from spider_agent.envs.live_shell import parse_psql


class LocalReaderContract(unittest.TestCase):
    def test_fixed_destination_and_submission(self):
        args, path, record = parse_psql("""psql -U postgres jabuti_sql -c 'COPY (SELECT 1) TO STDOUT WITH CSV HEADER' > foo.csv""")
        self.assertEqual(path, "foo.csv")
        self.assertEqual(record["requested_login"], "postgres")
        self.assertEqual(args[args.index("-U")+1], "pilot_reader")

    def test_task_introspection(self):
        for sql in (r"\dt", r"\d public.mantenedora", "SELECT * FROM public.mantenedora LIMIT 1;"):
            parse_psql("psql -c '" + sql + "'")

    def test_reject_non_task_actions(self):
        for command in ("psql -h another -c 'select 1'", "psql -c 'select 1' > ../other.csv",
                        "psql -c 'select 1; select 2'", "psql -c 'COPY (SELECT 1) TO PROGRAM x'",
                        "psql -c '\\! env'", "psql -c 'select 1' | bash"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                parse_psql(command)
