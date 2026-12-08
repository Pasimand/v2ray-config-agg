import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

from extract import extract_configs

SOURCES_FILE = "sources.json"


def remove_duplicates(input_list):
    unique_list = []
    for item in input_list:
        if item not in unique_list:
            unique_list.append(item)
    return unique_list


def load_webpage_addresses(path=SOURCES_FILE):
    """Read the channel list maintained by check_sources.py."""
    with open(path, encoding="utf-8") as file:
        data = json.load(file)
    entries = data["channels"] if isinstance(data, dict) else data
    addresses = []
    for entry in entries:
        if isinstance(entry, dict):
            entry = entry.get("channel") or entry.get("url")
        handle = str(entry).strip().rstrip("/").split("/")[-1].lstrip("@")
        addresses.append(f"https://t.me/s/{handle}")
    return remove_duplicates(addresses)


webpage_addresses = load_webpage_addresses()


def fetch_page(url):
    """Return the channel preview HTML, or None when the channel is unreachable."""
    try:
        response = requests.get(
            url,
            timeout=(10, 30),
            headers={"User-Agent": "Mozilla/5.0 (compatible; v2ray-config-agg/1.0)"},
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        # One dead or slow channel must not kill the whole run.
        print(f"skipping {url}: {exc}", file=sys.stderr)
        return None
    return response.text


with ThreadPoolExecutor(max_workers=8) as pool:
    html_pages = [page for page in pool.map(fetch_page, webpage_addresses) if page]

codes = []

for page in html_pages:
    codes.extend(extract_configs(page))

codes = remove_duplicates(codes)  # Remove duplicates, keep stable order

processed_codes = []

# Get the current date and time
current_date_time = datetime.now()

# Print the current month in letters
current_month = current_date_time.strftime("%b")

# Get the current day as a string
current_day = current_date_time.strftime("%d")

# Increase the current hour by 4 hours
new_date_time = current_date_time + timedelta(hours=4)

# Get the updated hour as a string
updated_hour = new_date_time.strftime("%H")

# Combine the strings to form the final result
final_string = f"{current_month}-{current_day}-{updated_hour}"
config_string = "#✅ " + str(final_string) + ":00-"

processed_codes = remove_duplicates(codes)

if not processed_codes:
    # Never replace a good config.txt with an empty one.
    sys.exit("no configs scraped; keeping existing config.txt untouched")

i = 0
with open("config.txt", "w", encoding="utf-8") as file:
    for code in processed_codes:
        if i == 0:
            config_string = "#🌐 Updated on " + final_string + ":00 | @config_kharaki"
        else:
            config_string = "#✅ " + str(final_string) + ":00-" + str(i)
        config_final = code + config_string
        file.write(config_final + "\n")
        i += 1
