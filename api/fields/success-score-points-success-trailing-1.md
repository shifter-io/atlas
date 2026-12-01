### Success score points (SUCCESS-TRAILING-1)

Every success score point (`/v1/home` `networks[].successScoreSpark` and `market.successScoreSpark`,
`/v1/rankings` `successScoreSpark`, `/v1/networks/{slug}/chart` `success[].score`) is its headline's
rule over the **trailing window of the range's length ending at the point**: for 24h, the 24 hours
ending at the end of the point's hour; for 7d and 30d, the 7 or 30 days ending at the end of its UTC
day (#1301, the owner's requirement of 17 Nov 2026).

- A network's point is the calculator's (`series[].success_score`): the window's Success x/10 rule
  (SUCCESS-ALL-8-1: each card target's distance from the best, their plain mean, shifted so the
  best network reads 10) over that trailing window's card target tries (a 24h point's browser
  targets over the 7 days ending at the point), the best network the kind's best over the same
  window. `status` `partial_targets` keeps the score. The market's is `1 + 9 ×` the median of the fleet networks' trailing success rates
  (`series[].trailing_success_rate`, the window's time-slot mean over that window), as
  `market.successScore` is of their window rates.
- So the **newest point is the headline**, exactly, and a steady network is a flat line at its
  headline. Neighbouring 24h points share 23 of their 24 hours.
- Why trailing: a point over its own hour or day alone (the rule of 17 Nov, a few hours long) was
  too noisy. An hour holds only the few countries whose daily test ran then (each country is tested
  once a day), and the hour's best network was the one that tested easy countries; at 1 point per
  percentage point below the best, a steady network read 1.0 in some hours.
- A trailing window reaching before the raw rows the calculator keeps (30 days; a 30d point's window
  reaches 60 days back) has the rows that exist.
- **A point needs one whole day of the network's data** in its trailing window
  (SUCCESS-FULL-DAY-1): each country is tested once a day, so less than a day holds only a few
  countries. A point ending less than 24 hours after the network's first HTTP request (the days before
  its data starts, and the day it starts in) is null with `not_enough_data`, never a score, and does
  not count for the best of the kind. On staging the 7d and 30d first-day points of networks live
  since 14 Nov 18:00 read 1.0 from six hours of tests; they are now empty. A network with less than
  a day of data has an empty newest point while its headline may have a value.

