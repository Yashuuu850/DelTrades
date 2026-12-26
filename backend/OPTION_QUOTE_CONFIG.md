# Public option quote feed settings

These settings affect read-only public option quote handling. They do not set
trading thresholds and do not enable REST fallback or order execution.

| Environment variable | Default | Meaning |
| --- | ---: | --- |
| `OPTION_QUOTE_HISTORY_CAPACITY` | `120` | Maximum observations retained per symbol. Must be at least 61 for the 60-observation statistical window. |
| `OPTION_QUOTE_MAX_AGE_SECONDS` | `8` | Maximum local monotonic age for a quote to be reported fresh. The initial default allows margin beyond Delta's documented five-second unchanged-data publication interval; tune from observed feed behavior. |
| `OPTION_QUOTE_MAX_OBSERVATION_GAP_SECONDS` | `15` | A longer receive-time gap clears that symbol's observation history before starting a new segment. |
| `OPTION_QUOTE_CLOCK_SKEW_TOLERANCE_SECONDS` | `2` | Maximum permitted exchange timestamp lead over local UTC time. |
| `OPTION_WS_RECONNECT_INITIAL_SECONDS` | `1` | Initial reconnect delay. |
| `OPTION_WS_RECONNECT_MAX_SECONDS` | `30` | Maximum reconnect delay; must be at least the initial delay. |
| `OPTION_MAX_MANAGED_SUBSCRIPTIONS` | `20` | Maximum exact option symbols accepted by the in-memory subscription manager. |

Invalid configuration prevents the application settings object from loading or
the quote store from being constructed. Reconnection backoff includes small
jitter. Freshness defaults are operational safeguards only and require
validation against actual feed timing before any later decision system uses
them.
