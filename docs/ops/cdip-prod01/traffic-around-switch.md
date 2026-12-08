# Kong traffic around the TLS switch (2026-12-08 22:49:15 UTC)

Source: Cloud Logging, Kong `proxy` container request entries, one hour either side of the switch.
(`kubectl logs` is not usable for this: it only returns the current rotated log file, so hour-long windows come back truncated.)

| Host | Hour before | Hour after | Change | Distinct client IPs before / after |
|---|---|---|---|---|
| `cdip-prod01.pamdas.org` | 27,601 (27,510 2xx, 91 3xx) | 26,931 (26,873 2xx, 56 3xx, 1 4xx, 1 5xx) | -2.4% | 475 / 450 |
| `cdip-api-prod01.pamdas.org` | 12,250 (12,188 2xx, 62 4xx) | 10,764 (10,704 2xx, 60 4xx) | -12.1% | 207 / 188 |

The API drop matches the normal time-of-day pattern: the same two hours on 2026-12-07 went from 11,348 to 10,193 (-10.2%).

API requests by client type, hour before -> hour after:

| User agent | Before | After |
|---|---|---|
| `python-httpx/0.24.1` | 5,935 | 4,564 |
| `python-httpx/0.28.1` | 3,478 | 3,595 |
| (none) | 2,094 | 1,995 |
| `IPC-garmin` | 428 | 367 |
| `Java/21.0.11` | 91 | 50 |
| `Python/3.10 aiohttp/3.8.1` | 61 | 55 |
| `Apache-HttpClient/4.5.14 (Java/17)` | 42 | 21 |
| `python-requests/2.31.0` | 9 | 24 |
| `Python/3.7 aiohttp/3.7.3` | 12 | 12 |

The only client types present before and absent after were a `Go-http-client/1.1` scanner (26 requests, probing paths
such as `/terraform.tfstate`) and the Let's Encrypt / cert-manager challenge validators. No integration client type
stopped calling after the certificate changed.
