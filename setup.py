#!/usr/bin/env python3
import os, sys, io, time, zipfile, base64, subprocess, traceback
import ctypes
import requests

API = "https://api.github.com"
TIMEOUT = 30

def log(m): print(m, flush=True)
def die(m, code=1): log(f"[!] {m}"); sys.exit(code)

def find_libsodium():
    """Termux doesn't put $PREFIX/lib in the linker search path."""
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    candidates = [
        os.path.join(prefix, "lib", "libsodium.so"),
        os.path.join(prefix, "lib", "libsodium.so.26"),
        os.path.join(prefix, "lib", "libsodium.so.23"),
        "/data/data/com.termux/files/usr/lib/libsodium.so",
        "/system/lib64/libsodium.so",
        "/usr/lib/x86_64-linux-gnu/libsodium.so",
        "/usr/local/lib/libsodium.so",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    # last resort: glob
    import glob
    for pat in [os.path.join(prefix, "lib", "libsodium.so*"),
                "/system/lib64/libsodium.so*"]:
        hits = glob.glob(pat)
        if hits:
            return hits[0]
    return None

def main():
    GH   = os.environ.get("GITHUB_TOKEN", "").strip()
    ROOT = os.environ.get("ROOT_AUTH_TOKEN", "").strip()

    log(f"[i] GITHUB_TOKEN length: {len(GH)}")
    log(f"[i] ROOT_AUTH_TOKEN length: {len(ROOT)}" if ROOT
        else "[i] ROOT_AUTH_TOKEN not set — build will run, upload skipped")

    if not GH:
        die("GITHUB_TOKEN is empty. Run: export GITHUB_TOKEN=ghp_...")
    if len(GH) < 20:
        die(f"GITHUB_TOKEN looks too short ({len(GH)} chars). Did the export truncate?")
    if GH.startswith("ghp_") and len(GH) < 40:
        log(f"[w] classic PAT is usually 40 chars; got {len(GH)}")
    if GH.startswith("github_pat_") and len(GH) < 80:
        log(f"[w] fine-grained PAT is usually 90+ chars; got {len(GH)}")

    S = requests.Session()
    S.headers.update({
        "Authorization": f"Bearer {GH}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })

    # --- step 1: auth ---
    log("[..] step 1: verifying GitHub token")
    try:
        r = S.get(f"{API}/user", timeout=TIMEOUT)
    except requests.RequestException as e:
        die(f"network error reaching GitHub: {e}")
    if r.status_code == 401:
        die("token rejected (401). It's wrong, expired, or revoked.")
    if r.status_code != 200:
        die(f"auth failed {r.status_code}: {r.text[:400]}")
    me = r.json()
    USER       = me["login"]
    USER_NAME  = me.get("name") or USER
    USER_EMAIL = me.get("email") or f"{USER}@users.noreply.github.com"
    log(f"[ok] authenticated as {USER}")

    # check scopes
    scopes = r.headers.get("X-OAuth-Scopes", "")
    log(f"[i] token scopes: {scopes or '(none reported — fine-grained PAT?)'}")
    need = {"repo", "workflow"}
    have = {s.strip() for s in scopes.split(",")} if scopes else set()
    if have and not need.issubset(have):
        log(f"[!] missing scopes: {need - have}")
        log("    edit token at https://github.com/settings/tokens — tick 'repo' and 'workflow'")
        die("fix token scopes and re-run")

    REPO = (os.environ.get("REPO_NAME")
            or os.path.basename(os.getcwd()).lower().replace(" ", "-"))
    log(f"[i] repo name: {REPO}")

    # --- step 2: create repo ---
    log("[..] step 2: creating repo (or reusing)")
    try:
        r = S.post(f"{API}/user/repos",
                   json={"name": REPO, "private": False, "auto_init": False},
                   timeout=TIMEOUT)
    except requests.RequestException as e:
        die(f"network error: {e}")
    if r.status_code == 201:
        log(f"[ok] repo created: {r.json()['html_url']}")
    elif r.status_code == 422:
        log(f"[ok] repo exists, reusing {USER}/{REPO}")
        # 422 could also mean org-level block; check message
        if "already exists" not in r.text.lower():
            log(f"[!] unexpected 422: {r.text[:400]}")
            die("repo creation returned 422 for an unclear reason")
    elif r.status_code == 403:
        die(f"403 — token lacks repo-create permission: {r.text[:400]}")
    else:
        die(f"repo create failed {r.status_code}: {r.text[:400]}")

    # --- step 3: workflow file ---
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
      - name: Install deps
        run: npm install
      - name: Build
        run: npm run build
      - name: Install Root SDK
        run: npm install -g @rootsdk/dev-tools
      - name: Package
        run: rootsdk build package
      - name: Upload
        env:
          ROOT_AUTH_TOKEN: ${{ secrets.ROOT_AUTH_TOKEN }}
        if: env.ROOT_AUTH_TOKEN != ''
        run: rootsdk upload package --file ./rootapp-*.pkg --authToken ${{ secrets.ROOT_AUTH_TOKEN }}
"""
    with open(".github/workflows/deploy.yml", "w") as f:
        f.write(workflow)
    log("[ok] workflow written")

    # --- step 4: git push ---
    log("[..] step 4: git init / commit / push")
    def run(*cmd, ok=True):
        p = subprocess.run(cmd, capture_output=True, text=True)
        if ok and p.returncode != 0:
            log(f"[!] command failed: {' '.join(cmd)}")
            log(p.stderr.strip()[:2000])
            log(p.stdout.strip()[:2000])
            die("git operation failed")
        return p

    if not os.path.isdir(".git"):
        run("git", "init")
        log("[ok] git initialized")
    else:
        log("[i] .git exists, reusing")

    run("git", "add", "-A")
    c = run("git", "-c", f"user.name={USER_NAME}", "-c", f"user.email={USER_EMAIL}",
            "commit", "-m", "deploy setup", ok=False)
    if c.returncode != 0:
        log(f"[i] commit skipped: {c.stdout.strip()[:200] or c.stderr.strip()[:200]}")

    run("git", "branch", "-M", "main")
    run("git", "remote", "remove", "origin", ok=False)
    url = f"https://{GH}@github.com/{USER}/{REPO}.git"
    run("git", "remote", "add", "origin", url)
    run("git", "push", "-u", "origin", "main", "--force")
    log("[ok] pushed")

    # --- step 5: secret ---
    if ROOT:
        log("[..] step 5: setting ROOT_AUTH_TOKEN secret")
        lib = find_libsodium()
        if not lib:
            log("[!] libsodium .so not found anywhere. Checked $PREFIX/lib and /system/lib64.")
            log("    Run: pkg install libsodium && ls $PREFIX/lib/libsodium.so*")
            die("libsodium missing")
        log(f"[i] using: {lib}")
        try:
            sodium = ctypes.cdll.LoadLibrary(lib)
        except OSError as e:
            die(f"could not load {lib}: {e}")

        init_rc = sodium.sodium_init()
        log(f"[i] sodium_init() = {init_rc}")
        if init_rc < 0:
            die("sodium_init failed")

        try:
            k = S.get(f"{API}/repos/{USER}/{REPO}/actions/secrets/public-key",
                      timeout=TIMEOUT).json()
        except requests.RequestException as e:
            die(f"could not fetch public key: {e}")
        if "key" not in k or "key_id" not in k:
            die(f"unexpected public-key response: {k}")
        pk = base64.b64decode(k["key"])
        log(f"[i] key_id: {k['key_id']}  pk_len: {len(pk)}")
        if len(pk) != 32:
            log(f"[w] expected 32-byte public key, got {len(pk)}")

        msg = ROOT.encode()
        sealed_len = len(msg) + 48  # crypto_box_SEALBYTES
        out = ctypes.create_string_buffer(sealed_len)

        sodium.crypto_box_seal.argtypes = [
            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_ulonglong, ctypes.c_char_p
        ]
        sodium.crypto_box_seal.restype = ctypes.c_int
        rc = sodium.crypto_box_seal(out, msg, len(msg), pk)
        if rc != 0:
            die(f"crypto_box_seal returned {rc}")

        r = S.put(f"{API}/repos/{USER}/{REPO}/actions/secrets/ROOT_AUTH_TOKEN",
                  json={"encrypted_value": base64.b64encode(out[:sealed_len]).decode(),
                        "key_id": k["key_id"]},
                  timeout=TIMEOUT)
        if r.status_code not in (201, 204):
            die(f"secret PUT failed {r.status_code}: {r.text[:400]}")
        log("[ok] secret set")

    # --- step 6: trigger workflow ---
    log("[..] step 6: triggering workflow")
    time.sleep(3)  # GitHub needs a moment to index the new workflow file
    for attempt in range(5):
        try:
            r = S.post(f"{API}/repos/{USER}/{REPO}/actions/workflows/deploy.yml/dispatches",
                       json={"ref": "main"}, timeout=TIMEOUT)
        except requests.RequestException as e:
            log(f"[w] attempt {attempt+1}: {e}"); time.sleep(4); continue
        if r.status_code == 204:
            log("[ok] workflow triggered"); break
        if r.status_code == 404:
            log(f"[w] attempt {attempt+1}: workflow not indexed yet (404), waiting")
            time.sleep(5); continue
        log(f"[w] attempt {attempt+1}: dispatch returned {r.status_code}: {r.text[:300]}")
        time.sleep(4)
    else:
        log("[!] could not dispatch after 5 tries")
        log(f"    open manually: https://github.com/{USER}/{REPO}/actions/workflows/deploy.yml")
        die("dispatch failed")

    # --- step 7: poll ---
    log("[..] step 7: waiting for run")
    run_id = None
    for _ in range(40):
        try:
            runs = S.get(f"{API}/repos/{USER}/{REPO}/actions/workflows/deploy.yml/runs",
                         params={"per_page": 1}, timeout=TIMEOUT).json().get("workflow_runs", [])
        except requests.RequestException:
            time.sleep(3); continue
        if runs:
            run_id = runs[0]["id"]; break
        time.sleep(2)
    if not run_id:
        log(f"[!] no run appeared — check https://github.com/{USER}/{REPO}/actions")
        die("no run found")
    log(f"[i] run id: {run_id}")

    last_status = None
    for _ in range(240):  # ~20 min at 5s
        try:
            d = S.get(f"{API}/repos/{USER}/{REPO}/actions/runs/{run_id}",
                      timeout=TIMEOUT).json()
        except requests.RequestException:
            time.sleep(5); continue
        if d.get("status") != last_status:
            log(f"[i] status: {d.get('status')} (conclusion: {d.get('conclusion')})")
            last_status = d.get("status")
        if d.get("status") == "completed":
            ok = d["conclusion"] == "success"
            log(f"\n[{'OK' if ok else 'FAIL'}] {d['conclusion']}")
            log(d["html_url"])
            if not ok:
                try:
                    jobs = S.get(f"{API}/repos/{USER}/{REPO}/actions/runs/{run_id}/jobs",
                                 timeout=TIMEOUT).json().get("jobs", [])
                except requests.RequestException:
                    jobs = []
                for j in jobs:
                    if j.get("conclusion") == "failure":
                        for step in j.get("steps", []):
                            if step.get("conclusion") == "failure":
                                log(f"[!] failed step: {step['name']}")
                        try:
                            lg = S.get(f"{API}/repos/{USER}/{REPO}/actions/jobs/{j['id']}/logs",
                                       timeout=TIMEOUT)
                        except requests.RequestException:
                            continue
                        if lg.status_code == 200 and lg.content[:2] == b"PK":
                            try:
                                z = zipfile.ZipFile(io.BytesIO(lg.content))
                                txt = "\n".join(z.read(n).decode(errors="replace")
                                                for n in z.namelist())
                                log("\n".join(txt.splitlines()[-40:]))
                            except Exception as e:
                                log(f"[w] could not read log zip: {e}")
                        else:
                            log(f"[w] log download returned {lg.status_code}")
            sys.exit(0 if ok else 1)
        time.sleep(5)
    die("timed out waiting for workflow")

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        log("\n[!] interrupted"); sys.exit(130)
    except Exception:
        log("\n[!] UNCAUGHT EXCEPTION:")
        traceback.print_exc()
        sys.exit(1)
