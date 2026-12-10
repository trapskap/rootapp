#!/usr/bin/env python3
import os, sys, io, time, zipfile, base64, subprocess, traceback
import ctypes, ctypes.util
import requests

API = "https://api.github.com"
TIMEOUT = 30

def log(m): print(m, flush=True)

def main():
    GH = os.environ.get("GITHUB_TOKEN", "")
    ROOT = os.environ.get("ROOT_AUTH_TOKEN", "")

    log(f"[i] GITHUB_TOKEN length: {len(GH)}")
    log(f"[i] ROOT_AUTH_TOKEN length: {len(ROOT)}" if ROOT else "[i] ROOT_AUTH_TOKEN not set — build will run, upload skipped")

    if not GH:
        log("[!] GITHUB_TOKEN is empty"); sys.exit(1)

    S = requests.Session()
    S.headers.update({
        "Authorization": f"Bearer {GH}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })

    log("[..] step 1: verifying GitHub token")
    r = S.get(f"{API}/user", timeout=TIMEOUT)
    if r.status_code != 200:
        log(f"[!] auth failed {r.status_code}: {r.text}"); sys.exit(1)
    me = r.json()
    USER = me["login"]
    USER_NAME = me.get("name") or USER
    USER_EMAIL = me.get("email") or f"{USER}@users.noreply.github.com"
    log(f"[ok] authenticated as {USER}")

    REPO = os.environ.get("REPO_NAME") or os.path.basename(os.getcwd()).lower().replace(" ", "-")
    log(f"[i] repo name: {REPO}")

    log("[..] step 2: creating repo (or reusing)")
    r = S.post(f"{API}/user/repos",
               json={"name": REPO, "private": False, "auto_init": False},
               timeout=TIMEOUT)
    if r.status_code == 201:
        log(f"[ok] repo created: {r.json()['html_url']}")
    elif r.status_code == 422:
        log(f"[ok] repo exists, reusing {USER}/{REPO}")
    else:
        log(f"[!] repo create failed {r.status_code}: {r.text}"); sys.exit(1)

    log("[..] step 3: writing workflow file")
    os.makedirs(".github/workflows", exist_ok=True)
    workflow = """name: Deploy Root Bot
on:
  workflow_dispatch:
  push:
    branches: [main]
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: '24'
      - run: npm install
      - run: npm run build
      - run: npm install -g @rootsdk/dev-tools
      - run: rootsdk build package
      - name: Upload
        if: ${{ secrets.ROOT_AUTH_TOKEN != '' }}
        run: rootsdk upload package --file ./rootapp-*.pkg --authToken ${{ secrets.ROOT_AUTH_TOKEN }}
"""
    with open(".github/workflows/deploy.yml", "w") as f:
        f.write(workflow)
    log("[ok] workflow written")

    log("[..] step 4: git init / commit / push")
    def run(*cmd, ok=True):
        p = subprocess.run(cmd, capture_output=True, text=True)
        if ok and p.returncode != 0:
            log(f"[!] command failed: {' '.join(cmd)}")
            log(p.stderr.strip()[:2000])
            sys.exit(1)
        return p

    if not os.path.isdir(".git"):
        run("git", "init")
        log("[ok] git initialized")

    # pass identity inline; no git config needed
    run("git", "add", ".")
    c = run("git", "-c", f"user.name={USER_NAME}", "-c", f"user.email={USER_EMAIL}",
            "commit", "-m", "deploy setup", ok=False)
    if c.returncode != 0:
        log(f"[i] commit skipped (nothing to commit or first run): {c.stdout.strip()[:200]}")

    run("git", "branch", "-M", "main")
    run("git", "remote", "remove", "origin", ok=False)
    url = f"https://{GH}@github.com/{USER}/{REPO}.git"
    run("git", "remote", "add", "origin", url)
    run("git", "push", "-u", "origin", "main", "--force")
    log("[ok] pushed")

    if ROOT:
        log("[..] step 5: setting ROOT_AUTH_TOKEN secret via libsodium/ctypes")
        lib = ctypes.util.find_library("sodium")
        if not lib:
            log("[!] libsodium not found. Run: pkg install libsodium"); sys.exit(1)
        log(f"[i] libsodium: {lib}")
        sodium = ctypes.cdll.LoadLibrary(lib)
        log(f"[i] sodium_init() = {sodium.sodium_init()}")

        k = S.get(f"{API}/repos/{USER}/{REPO}/actions/secrets/public-key",
                  timeout=TIMEOUT).json()
        pk = base64.b64decode(k["key"])
        log(f"[i] public key id: {k['key_id']}, pk len: {len(pk)}")

        msg = ROOT.encode()
        sealed_len = len(msg) + 48
        out = ctypes.create_string_buffer(sealed_len)

        sodium.crypto_box_seal.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_ulonglong, ctypes.c_char_p
        ]
        sodium.crypto_box_seal.restype = ctypes.c_int
        rc = sodium.crypto_box_seal(out, msg, len(msg), pk)
        if rc != 0:
            log(f"[!] crypto_box_seal failed rc={rc}"); sys.exit(1)

        r = S.put(f"{API}/repos/{USER}/{REPO}/actions/secrets/ROOT_AUTH_TOKEN",
                  json={"encrypted_value": base64.b64encode(out[:sealed_len]).decode(),
                        "key_id": k["key_id"]},
                  timeout=TIMEOUT)
        if r.status_code not in (201, 204):
            log(f"[!] secret put failed {r.status_code}: {r.text}"); sys.exit(1)
        log("[ok] secret set")

    log("[..] step 6: triggering workflow")
    time.sleep(3)  # let GitHub index the new workflow file
    r = S.post(f"{API}/repos/{USER}/{REPO}/actions/workflows/deploy.yml/dispatches",
               json={"ref": "main"}, timeout=TIMEOUT)
    if r.status_code != 204:
        log(f"[!] dispatch failed {r.status_code}: {r.text}")
        log(f"[i] opening the workflow page manually also works:")
        log(f"    https://github.com/{USER}/{REPO}/actions/workflows/deploy.yml")
        sys.exit(1)
    log("[ok] workflow triggered")

    log("[..] step 7: waiting for run")
    run_id = None
    for _ in range(30):
        runs = S.get(f"{API}/repos/{USER}/{REPO}/actions/workflows/deploy.yml/runs",
                     params={"per_page": 1}, timeout=TIMEOUT).json().get("workflow_runs", [])
        if runs:
            run_id = runs[0]["id"]; break
        time.sleep(2)
    if not run_id:
        log("[!] no run found — check Actions tab manually"); sys.exit(1)
    log(f"[i] run id: {run_id}")

    last_status = None
    while True:
        d = S.get(f"{API}/repos/{USER}/{REPO}/actions/runs/{run_id}", timeout=TIMEOUT).json()
        if d["status"] != last_status:
            log(f"[i] status: {d['status']}")
            last_status = d["status"]
        if d["status"] == "completed":
            ok = d["conclusion"] == "success"
            log(f"\n[{'OK' if ok else 'FAIL'}] {d['conclusion']}")
            log(d["html_url"])
            if not ok:
                jobs = S.get(f"{API}/repos/{USER}/{REPO}/actions/runs/{run_id}/jobs",
                             timeout=TIMEOUT).json()["jobs"]
                for j in jobs:
                    if j["conclusion"] == "failure":
                        for step in j["steps"]:
                            if step["conclusion"] == "failure":
                                log(f"[!] failed step: {step['name']}")
                        lg = S.get(f"{API}/repos/{USER}/{REPO}/actions/jobs/{j['id']}/logs",
                                   timeout=TIMEOUT)
                        if lg.status_code == 200 and lg.content[:2] == b"PK":
                            z = zipfile.ZipFile(io.BytesIO(lg.content))
                            txt = "\n".join(z.read(n).decode(errors="replace") for n in z.namelist())
                            log("\n".join(txt.splitlines()[-40:]))
            sys.exit(0 if ok else 1)
        time.sleep(5)

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        log("\n[!] UNCAUGHT EXCEPTION:")
        traceback.print_exc()
        sys.exit(1)
