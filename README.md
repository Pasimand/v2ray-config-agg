# v2ray-config-agg
Aggregate V2RAY configurations from Telegram channels.


### How to use

1. Download any v2ray client that supports subscriptions.
2. Add "https://raw.githubusercontent.com/Pasimand/v2ray-config-agg/main/config.txt" as the subscription URL.
3. Update subscription for a fresh set of v2ray configurations.

### Notices

1. Servers are updated every 12 hours at 02:00 and 14:00 (+00:00 UTC).
2. Not all servers may respond, some might be outdated.

### How sources are maintained

* `sources.json` is the source list. `config.py` only reads channels from it.
* `extract.py` pulls config URIs out of the whole channel preview page, not only
  out of `<code>` tags, because channels also post configs in `<pre>` blocks and
  plain message text.
* Every 12 hours `config.py` rebuilds `config.txt` from those channels.
* On the 1st of every month `.github/workflows/sources.yml` runs
  `check_sources.py`, which probes each channel's public preview page:
  * a channel whose newest post is older than 30 days is **expired** and removed
    from `sources.json` (logged in `expired_sources.json`);
  * a channel with no public preview (deleted, private, banned, previews off) is
    expired as well;
  * channels that could not be reached at all are kept, never dropped on a
    network error, and the run refuses to prune more than half of the list at
    once (use `--force` if that is genuine).
* `candidates.json` holds not-yet-used channels collected from maintained
  public lists (ALIILAPRO/v2rayNG-Config, miladtahanian/Config-Collector,
  V2RayRoot/V2RayConfig, MohammadBahemmat/V2ray-Collector). Each monthly run
  promotes at most 40 that are active and actually contain configs, most
  productive first.

Run it locally:

```sh
python check_sources.py                                   # report only
python check_sources.py --prune                           # expire dead/stale channels
python check_sources.py --prune --add candidates.json      # + promote candidates
```

To add new candidates, append handles (or `t.me` URLs) to `candidates.json`.
