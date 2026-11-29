"""Tests for the FIT helpers and the choice of account in tools/medplum_agent.py. No network, no FIT SDK needed.

    python3 -m unittest discover -s tests -v
"""

import contextlib
import datetime as dt
import io
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent / "tools"
if not (TOOLS / "medplum_agent.py").is_file():          # e.g. inside the Docker image, which has no tools/
    raise unittest.SkipTest("tools/medplum_agent.py is not present")
sys.path.insert(0, str(TOOLS))
import medplum_agent as ma  # noqa: E402

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 30, 11, 20, 41, tzinfo=UTC)


def run_messages(sport="running"):
    return {
        "session_mesgs": [{"sport": sport}],
        "record_mesgs": [
            {"timestamp": T0, "position_lat": 119304647, "position_long": 238609294, "distance": 0.0,
             "enhanced_speed": 2.5, "enhanced_altitude": 4.19, "heart_rate": 94, "cadence": 80,
             "fractional_cadence": 0.5, "power": 210, "stance_time": 250.0},
            {"timestamp": T0 + dt.timedelta(seconds=1), "distance": 2.5, "enhanced_speed": 0.0, "heart_rate": 95},
        ],
        "lap_mesgs": [{"start_time": T0, "total_distance": 1000.0, "avg_heart_rate": 140, "intensity": "active",
                       "unknown_field": 1}],
    }


class FitTests(unittest.TestCase):
    def test_records_units_and_local_time(self):
        rows = ma.fit_records(run_messages(), "+07:00")
        first, second = rows
        self.assertEqual(first["time"], "2026-09-30T18:20:41+07:00")
        self.assertEqual((first["elapsed_s"], second["elapsed_s"]), (0, 1))
        self.assertEqual(first["cadence_spm"], 161.0)                 # 2 x (80 + 0.5) steps/min
        self.assertEqual(first["pace_min_per_km"], 6.67)              # 1000 / 2.5 m/s / 60
        self.assertIsNone(second["pace_min_per_km"])                  # standing still: no pace
        self.assertAlmostEqual(first["lat"], 10.0, places=5)          # semicircles -> degrees
        self.assertAlmostEqual(first["lon"], 20.0, places=5)
        self.assertEqual(first["altitude_m"], 4.2)

    def test_no_gps_and_unused_columns_dropped(self):
        rows = ma.fit_records(run_messages(), "+07:00", gps=False)
        self.assertNotIn("lat", rows[0])
        self.assertNotIn("temperature_c", rows[0])                    # never present in this file

    def test_cycling_cadence_stays_rpm(self):
        rows = ma.fit_records(run_messages("cycling"), "+00:00")
        self.assertEqual(rows[0]["cadence_rpm"], 80)
        self.assertNotIn("cadence_spm", rows[0])

    def test_laps(self):
        laps = ma.fit_laps(run_messages(), "+07:00")
        self.assertEqual(laps, [{"lap": 1, "start": "2026-09-30T18:20:41+07:00", "total_distance": 1000.0,
                                 "avg_heart_rate": 140, "intensity": "active"}])


SYS = ma.PATIENT_SYSTEM


def patient_row(pid, user, name):
    return {"id": pid, "identifier": [{"system": SYS, "value": user}], "name": [{"text": name}]}


class WhoseData(unittest.TestCase):
    """One server may hold several Garmin accounts: a made-up Medplum answers, nothing is called."""

    def serve(self, rows):
        self.asked = []
        saved = ma.graphql, ma._patients, dict(ma.ENV)

        def restore():
            ma.graphql, ma._patients = saved[0], saved[1]
            ma.ENV.clear()
            ma.ENV.update(saved[2])
        self.addCleanup(restore)

        def graphql(query, variables=None):
            self.asked.append((query, variables))
            return {"data": {"PatientList": rows, "ObservationList": []}}
        ma.graphql, ma._patients = graphql, None
        ma.ENV.pop("GARMIN_PATIENT", None)

    def refused(self, call):
        with self.assertRaises(SystemExit) as stop, contextlib.redirect_stderr(io.StringIO()) as err:
            call()
        self.assertEqual(stop.exception.code, 2)
        return err.getvalue()

    def test_one_account_needs_no_name(self):
        self.serve([patient_row("p1", "42", "Me")])
        self.assertEqual(ma.subject(), "Patient/p1")
        self.assertEqual(ma.key("2026-01-02/steps"), "42/2026-01-02/steps")

    def test_several_accounts_and_none_named_is_refused(self):
        self.serve([patient_row("p1", "42", "Me"), patient_row("p2", "43", "Lan")])
        said = self.refused(ma.subject)
        self.assertIn("--patient", said)
        self.assertIn("p1", said)
        self.assertIn("p2", said)

    def test_the_named_account_is_used_by_patient_id_or_garmin_user_id(self):
        self.serve([patient_row("p1", "42", "Me"), patient_row("p2", "43", "Lan")])
        ma.ENV["GARMIN_PATIENT"] = "p2"
        self.assertEqual((ma.subject(), ma.key("x")), ("Patient/p2", "43/x"))
        ma.ENV["GARMIN_PATIENT"] = "42"
        self.assertEqual(ma.subject(), "Patient/p1")
        ma.ENV["GARMIN_PATIENT"] = "Patient/p2"
        self.assertEqual(ma.subject(), "Patient/p2")

    def test_a_name_that_is_nobody_here_is_refused_not_guessed(self):
        self.serve([patient_row("p1", "42", "Me")])
        ma.ENV["GARMIN_PATIENT"] = "p9"
        self.assertIn("no Garmin Patient", self.refused(ma.subject))

    def test_a_patient_of_another_source_is_not_an_account(self):
        other = {"id": "h1", "identifier": [{"system": "https://example.org/hka-user", "value": "u_x"}]}
        self.serve([patient_row("p1", "42", "Me"), other])
        self.assertEqual(ma.subject(), "Patient/p1")

    def test_the_workout_list_is_one_persons(self):
        self.serve([patient_row("p1", "42", "Me"), patient_row("p2", "43", "Lan")])
        ma.ENV["GARMIN_PATIENT"] = "p2"
        ma.list_workouts()
        query, variables = self.asked[-1]
        self.assertIn("subject: $s", query)
        self.assertEqual(variables["s"], "Patient/p2")

    def test_a_query_that_lists_across_accounts_is_found(self):
        for query in ('{ ObservationList(code: "x", _count: 5) { id } }',
                      "{ ObservationList { id } }",
                      '{ DocumentReferenceList(_sort: "-date") { id } }',
                      '{ ObservationConnection(code: "x") { count } }',
                      '{ a: ObservationList(subject: "Patient/p1") { id } b: ObservationList(code: "x") { id } }'):
            self.assertIsNotNone(ma.unscoped_query(query), query)
        for query in ('{ ObservationList(subject: "Patient/p1", code: "x") { id } }',
                      'query($s: String) { ObservationList(code: "x", subject: $s) { id } }',
                      '{ DeviceList(patient: "Patient/p1") { id } }',
                      '{ ObservationList(identifier: "sys|42/2026-01-02/steps") { id } }',
                      '{ PatientList { id } }', '{ CodeSystemList(url: "u") { version } }',
                      '{ Observation(id: "o1") { id } }'):
            self.assertIsNone(ma.unscoped_query(query), query)

    def test_the_graphql_command_refuses_it_only_with_several_accounts(self):
        query = '{ ObservationList(code: "x") { id } }'
        self.serve([patient_row("p1", "42", "Me")])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ma.main(["graphql", query]), 0)
        self.serve([patient_row("p1", "42", "Me"), patient_row("p2", "43", "Lan")])
        said = self.refused(lambda: ma.main(["graphql", query]))
        self.assertIn("subject", said)
        self.assertNotIn(query, [q for q, _ in self.asked])          # it never reached the server
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ma.main(["graphql", '{ ObservationList(subject: "Patient/p2", code: "x") { id } }']), 0)

    def test_patient_is_an_option_before_any_command(self):
        self.serve([patient_row("p1", "42", "Me"), patient_row("p2", "43", "Lan")])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ma.main(["--patient", "p2", "fit", "list"]), 0)
        self.assertEqual(self.asked[-1][1]["s"], "Patient/p2")
        self.assertEqual(out.getvalue().strip(), "[]")


if __name__ == "__main__":
    unittest.main()
