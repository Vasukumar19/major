"""Save the official SWE-bench Lite records of some tasks. Usage: records.py TASK_LIST CA_FILE OUTPUT.jsonl"""
import base64
import json
import sys
import time
import urllib.request

ROWS = "https://datasets-server.huggingface.co/rows?dataset=SWE-bench%2FSWE-bench_Lite&config=default&split=test&offset={}&length=100"
task_list, ca_file, output = sys.argv[1:]

with open(task_list) as file:
    wanted = set(file.read().split())
rows = []
for offset in (0, 100, 200):
    with urllib.request.urlopen(ROWS.format(offset), timeout=60) as reply:
        rows += [r["row"] for r in json.load(reply)["rows"]]
    time.sleep(1)

with open(ca_file, "rb") as file:
    ca = base64.b64encode(b"\n" + file.read()).decode()
trust = f"""echo {ca} | base64 -d >> "$(python -c 'import requests.certs as c; print(c.where())')\""""
rows = [r for r in rows if r["instance_id"] in wanted]
for row in rows:
    if row["repo"] == "psf/requests":  # The only change: the container trusts the local copy of httpbin.org.
        assert "cd /testbed\n" in row["eval_script"]
        row["eval_script"] = row["eval_script"].replace("cd /testbed\n", f"cd /testbed\n{trust}\n", 1)
with open(output, "w") as file:
    file.writelines(json.dumps(row) + "\n" for row in rows)
print(f"{len(rows)} of {len(wanted)} records saved")
sys.exit(len(rows) != len(wanted))
