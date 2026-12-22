# Five-year simulation

`simulate.py` replays five simulated years (2027-01-01 to 2031-12-31, 1826 days, including the
2028-02-29 leap day) of one million users against the app's own billing, signup, payment, guardrail and
cache code, offline. Redis is fakeredis; Stripe, PayPal, Google and the LLM are fakes; the clock is
simulated. See the docstring at the top of `simulate.py` for exactly what is faked.

```bash
# one scenario
.venv/bin/python sim/simulate.py --scenario steady --seed 101 --out /tmp/sim/steady
# all three in parallel, then a Markdown summary
sim/run_all.sh /tmp/sim
# a quick smoke run
.venv/bin/python sim/simulate.py --scenario abuse --seed 9 --users 20000 --requests 6000 --days 400 --out /tmp/sim/smoke
```

Scenarios: `steady` (arrivals grow linearly), `viral` (35% of all users arrive in ten days in 2028,
across the leap day, plus LLM price spikes), `abuse` (more farmers, webhook replayers, concurrent
spenders and proof sharers). Each run writes `result.json`; `summarize.py` turns results into tables.
The exit status is 1 when any invariant was violated or any unexpected exception was raised.

A full run (1,000,000 users, 150,000 parse requests) takes about 35-40 minutes on one core and about
1.6 GB of memory.
