# v2ray-config-agg
Aggregate V2RAY configurations from Telegram channels.


### How to use

1. Download any v2ray client that supports subscriptions.
2. Add "https://raw.githubusercontent.com/Pasimand/v2ray-config-agg/main/verified.txt" as the subscription URL
   (or `config.txt` for the unfiltered list).
3. Update subscription for a fresh set of v2ray configurations.

`verified.txt` only contains configs that answered real HTTP traffic through
xray from the machine that ran the last check; the latency of that check is in
each entry's label, fastest first.

### Notices

1. `config.txt` is rebuilt and `verified.txt` is re-checked every 24 hours at
   02:00 (+00:00 UTC).
2. Verification runs from a GitHub-hosted runner, so it measures reachability
   from a datacenter, not from your network. A config that fails the check can
   still work for you, and vice versa; use `config.txt` if you want everything.

### How sources are maintained

* `sources.json` is the source list. `config.py` only reads channels from it.
* `extract.py` pulls config URIs out of the whole channel preview page, not only
  out of `<code>` tags, because channels also post configs in `<pre>` blocks and
  plain message text.
* Every 24 hours `config.py` rebuilds `config.txt` from those channels.
* `verify.py` then converts every config into an xray outbound and loads them
  into one xray process per batch of 200: a single socks inbound with one
  authenticated user per config, each user routed to its own outbound. It
  fetches a 204 endpoint through each one and writes the ones that answered to
  `verified.txt`, sorted by latency.
* Configs the bundled xray cannot even load (retired ciphers, unencrypted VLESS
  to a public endpoint, malformed links) are dropped before testing, so one bad
  link does not invalidate the whole batch.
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

### Verifying locally

```sh
# xray 25.x: v26 removed allowInsecure, which many public configs still set
mkdir -p xray-bin && cd xray-bin
curl -sSLO https://github.com/XTLS/Xray-core/releases/download/v25.12.8/Xray-linux-64.zip
unzip -q Xray-linux-64.zip && chmod +x xray && cd ..

python verify.py                     # full pass, writes verified.txt
python verify.py --limit 200         # quick sample
python verify.py --dry-run           # no file written
```
