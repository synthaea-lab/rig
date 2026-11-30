# Reports from the runners' own judges

Copies of the last report each runner wrote while it still judged and rendered on its own,
before the host-side judge (`tools/judge.py`). `tests/test_report.py` rebuilds a run file from
each and checks the single judge gives the same verdicts and the same report. They are frozen
here because `reports/` holds the newest run per machine and day, which the judge itself now
writes. Do not edit them.
