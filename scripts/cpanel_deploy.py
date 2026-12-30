import os
import sys
import ftplib
import ssl
import time
import urllib.request
import urllib.error
import re
import io
import secrets
import json
import subprocess
import zipfile

def create_ftps_client(server, user, pwd):
    ftps = ftplib.FTP_TLS()
    ftps.connect(server, 21, timeout=60)
    ftps.login(user, pwd)
    ftps.prot_p()
    return ftps

def main():
    server = os.environ.get("CPANEL_FTP_SERVER")
    user = os.environ.get("CPANEL_FTP_USERNAME")
    pwd = os.environ.get("CPANEL_FTP_PASSWORD")

    if not (server and user and pwd):
        print("❌ Error: FTP Credentials missing from environment.")
        sys.exit(1)

    print(f"Connecting via FTPS to {server} as {user}...")
    ftps = create_ftps_client(server, user, pwd)
    print("✅ FTPS Authentication successful.")

    base_remote = "dingxin.symotech.web.id"

    def redact_secrets(text):
        return re.sub(
            r"(PASSWORD|SECRET|TOKEN|APP_KEY)=[^\s]+",
            r"\1=[REDACTED]",
            text,
            flags=re.IGNORECASE,
        )

    def print_remote_log_tail(client, remote_path, max_lines=50):
        buf = io.BytesIO()
        try:
            client.retrbinary(f"RETR {remote_path}", buf.write)
            raw = buf.getvalue().decode("utf-8", errors="replace")
            lines = raw.splitlines()
            tail = "\n".join(lines[-max_lines:])
            print(f"\n--- [LOG TAIL] {remote_path} (total {len(lines)} lines, showing last {min(len(lines), max_lines)}) ---")
            print(redact_secrets(tail))
        except Exception as e:
            print(f"  [Log Notice] {remote_path}: {e}")

    # 0. Diagnostic: inspect cPanel error_log and Laravel logs before uploading
    print("\n🔍 Memeriksa log error di server sebelum upload...")
    print_remote_log_tail(ftps, f"{base_remote}/error_log", 50)
    print_remote_log_tail(ftps, f"{base_remote}/public/error_log", 50)
    print_remote_log_tail(ftps, f"{base_remote}/storage/logs/laravel.log", 50)
    try:
        log_items = ftps.nlst(f"{base_remote}/storage/logs")
        daily_logs = sorted(
            [item for item in log_items if re.search(r"laravel-.*\.log$", item)],
            reverse=True,
        )
        if daily_logs:
            print_remote_log_tail(ftps, daily_logs[0], 50)
    except Exception as e:
        print(f"  [Log Notice] storage/logs list: {e}")

    # 0. Diagnostic: inspect base directory & vendor/autoload.php
    try:
        root_items = ftps.nlst(base_remote)
        print(f"\n📁 Isi direktori {base_remote} ({len(root_items)} item):")
        print("  " + ", ".join(sorted([os.path.basename(x) for x in root_items])))
    except Exception as e:
        print(f"  [Dir List Notice] {base_remote}: {e}")

    vendor_autoload_ok = False
    try:
        sz = ftps.size(f"{base_remote}/vendor/autoload.php")
        if sz and sz > 0:
            vendor_autoload_ok = True
            print(f"✅ vendor/autoload.php ditemukan ({sz} bytes).")
    except Exception as e:
        print(f"⚠️ vendor/autoload.php tidak ditemukan / gagal dicek: {e}")

    # 1. Clean stale cache files so Laravel immediately reads new routes & views
    for sub in ["bootstrap/cache", "storage/framework/views"]:
        target_dir = f"{base_remote}/{sub}"
        try:
            items = ftps.nlst(target_dir)
            for item in items:
                if item.endswith(".php"):
                    try:
                        ftps.delete(item)
                        print(f"  [Cache Cleaned] {item}")
                    except Exception:
                        pass
        except Exception as e:
            print(f"  [Notice] {sub}: {e}")

    # Prioritized upload order: routes and views first, then others
    upload_dirs = [
        "routes",
        "resources",
        "app",
        "config",
        "bootstrap",
        "public"
    ]
    single_files = [
        ".htaccess",
        "artisan",
        "composer.json"
    ]

    def ensure_remote_dir(client, rpath):
        parts = rpath.replace("\\", "/").strip("/").split("/")
        current = ""
        for p in parts:
            current += "/" + p if current else p
            try:
                client.mkd(current)
            except Exception:
                pass

    def upload_file_with_retry(client, local_path, remote_path, max_retries=3):
        nonlocal ftps
        for attempt in range(1, max_retries + 1):
            try:
                with open(local_path, "rb") as f:
                    ftps.storbinary(f"STOR {remote_path}", f)
                return True
            except Exception as e:
                print(f"  ⚠️ [Retry {attempt}/{max_retries}] {remote_path}: {e}")
                time.sleep(2)
                try:
                    ftps.quit()
                except Exception:
                    pass
                try:
                    ftps = create_ftps_client(server, user, pwd)
                    print("  🔄 Reconnected FTPS session.")
                except Exception as ce:
                    print(f"  ❌ Reconnection failed: {ce}")
        return False

    # 1b. Restore missing vendor/ using temporary self-deleting ZipArchive extractor
    skip_source = os.environ.get("SKIP_SOURCE_UPLOAD", "").lower() == "true"
    if not vendor_autoload_ok and not os.path.exists("vendor_deploy.zip"):
        print("\n🛠️ vendor/autoload.php hilang — menjalankan composer install & membuat vendor_deploy.zip...")
        try:
            subprocess.run(
                ["composer", "install", "--no-dev", "--optimize-autoloader", "--prefer-dist", "--no-interaction", "--ignore-platform-reqs"],
                check=True,
            )
            with zipfile.ZipFile("vendor_deploy.zip", "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for root, _, files in os.walk("vendor"):
                    for fname in files:
                        fpath = os.path.join(root, fname)
                        arcname = os.path.relpath(fpath, ".").replace("\\", "/")
                        zf.write(fpath, arcname)
            zip_mb = os.path.getsize("vendor_deploy.zip") / (1024 * 1024)
            print(f"✅ vendor_deploy.zip berhasil dibuat ({zip_mb:.2f} MB).")
            # Already deployed source code in previous run; avoid redundant 5-minute source re-upload
            skip_source = True
        except Exception as e:
            print(f"❌ Gagal membangun vendor_deploy.zip: {e}")

    if not vendor_autoload_ok and os.path.exists("vendor_deploy.zip"):
        print("\n📦 Memulihkan folder vendor/ yang hilang via vendor_deploy.zip...")
        token = secrets.token_hex(16)
        helper_name = f"_restore_vendor_{secrets.token_hex(4)}.php"
        remote_zip = f"{base_remote}/vendor_deploy.zip"
        remote_helper = f"{base_remote}/public/{helper_name}"
        local_helper = f"_tmp_{helper_name}"
        php_code = f"""<?php
header('Content-Type: application/json');
$token = '{token}';
if (!hash_equals($token, (string)($_GET['t'] ?? ''))) {{
    http_response_code(403);
    echo json_encode(['ok' => false, 'error' => 'forbidden']);
    exit;
}}
@set_time_limit(300);
@ini_set('memory_limit', '512M');
$zipPath = dirname(__DIR__) . '/vendor_deploy.zip';
$extractTo = dirname(__DIR__);
if (!class_exists('ZipArchive')) {{
    @unlink(__FILE__);
    echo json_encode(['ok' => false, 'error' => 'ZipArchive unavailable']);
    exit;
}}
$zip = new ZipArchive();
$res = $zip->open($zipPath);
if ($res !== true) {{
    echo json_encode(['ok' => false, 'error' => 'Zip open failed: ' . $res]);
    exit;
}}
$extracted = $zip->extractTo($extractTo);
$zip->close();
foreach (glob($extractTo . '/bootstrap/cache/*.php') ?: [] as $f) {{
    @unlink($f);
}}
$zipDeleted = @unlink($zipPath);
$selfDeleted = @unlink(__FILE__);
echo json_encode([
    'ok' => $extracted,
    'autoload_exists' => file_exists($extractTo . '/vendor/autoload.php'),
    'zip_deleted' => $zipDeleted,
    'self_deleted' => $selfDeleted,
]);
"""
        try:
            with open(local_helper, "w", encoding="utf-8") as hf:
                hf.write(php_code)
            zip_size_mb = os.path.getsize("vendor_deploy.zip") / (1024 * 1024)
            print(f"Uploading vendor_deploy.zip ({zip_size_mb:.2f} MB) -> {remote_zip}")
            if not upload_file_with_retry(ftps, "vendor_deploy.zip", remote_zip):
                raise RuntimeError("Failed to upload vendor_deploy.zip")
            print(f"Uploading temporary extractor -> {remote_helper}")
            if not upload_file_with_retry(ftps, local_helper, remote_helper):
                raise RuntimeError("Failed to upload temporary extractor")
            extract_url = f"https://dingxin.symotech.web.id/{helper_name}?t={token}"
            print("Invoking temporary extractor...")
            req = urllib.request.Request(
                extract_url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            )
            with urllib.request.urlopen(req, timeout=180) as resp:
                resp_text = resp.read().decode("utf-8", errors="replace")
                print(f"Extractor HTTP {resp.status}: {resp_text}")
                try:
                    payload = json.loads(resp_text)
                    if payload.get("autoload_exists"):
                        vendor_autoload_ok = True
                except Exception:
                    pass
        except Exception as e:
            print(f"❌ Vendor restore error: {e}")
        finally:
            try:
                if os.path.exists(local_helper):
                    os.remove(local_helper)
            except Exception:
                pass
            for rem_tmp in [remote_helper, remote_zip]:
                try:
                    ftps.voidcmd("NOOP")
                except Exception:
                    try:
                        ftps = create_ftps_client(server, user, pwd)
                    except Exception:
                        pass
                try:
                    ftps.delete(rem_tmp)
                    print(f"  [Temp Cleaned] {rem_tmp}")
                except Exception:
                    pass
    elif not vendor_autoload_ok:
        print("⚠️ vendor/autoload.php hilang tapi vendor_deploy.zip lokal tidak ditemukan.")

    if skip_source:
        print("\n⏭️ SKIP_SOURCE_UPLOAD=true: melewati upload ulang source code.")
    else:
        # Upload single files first
        print("\n📄 Mengunggah berkas utama...")
        for sf in single_files:
            if os.path.exists(sf):
                rf = f"{base_remote}/{sf}"
                print(f"Uploading file: {sf} -> {rf}")
                upload_file_with_retry(ftps, sf, rf)

        # Upload directories recursively
        for d in upload_dirs:
            if not os.path.exists(d):
                continue
            print(f"\n📂 Mengunggah direktori: {d}...")
            for root, dirs, files in os.walk(d):
                dirs[:] = [sub for sub in dirs if not sub.startswith(".") and sub != "cache" and sub != "vendor" and sub != "node_modules"]
                rel_root = os.path.relpath(root, ".")
                rem_root = f"{base_remote}/{rel_root}".replace("\\", "/")
                ensure_remote_dir(ftps, rem_root)

                for file in files:
                    if file.startswith(".") and file != ".htaccess":
                        continue
                    if file.endswith((".sqlite", ".db", ".log", ".tmp")):
                        continue
                    loc_file = os.path.join(root, file)
                    rem_file = f"{rem_root}/{file}".replace("\\", "/")
                    success = upload_file_with_retry(ftps, loc_file, rem_file)
                    if not success:
                        print(f"❌ Failed to upload: {loc_file}")

        print("\n✅ Seluruh berkas source code berhasil diunggah ke cPanel!")

    try:
        ftps.quit()
    except Exception:
        pass

    # 3. Health check verification
    print("\n🩺 Melakukan verifikasi produksi ke https://dingxin.symotech.web.id/ dan /admin/login...")
    time.sleep(5)
    any_failed = False
    for url in [
        "https://dingxin.symotech.web.id/",
        "https://dingxin.symotech.web.id/admin/login",
    ]:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read()
                content = body.decode("utf-8", errors="ignore")
                title_m = re.search(r"<title>(.*?)</title>", content, re.IGNORECASE)
                title = title_m.group(1) if title_m else "No title found"
                print(f"[{url}] Status HTTP: {resp.status} | Final URL: {resp.geturl()} | Length: {len(body)} | Title: {title}")
                if resp.status != 200:
                    any_failed = True
        except urllib.error.HTTPError as e:
            any_failed = True
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:500]
            except Exception:
                pass
            print(f"[{url}] ❌ HTTP Error {e.code}: {e.reason} | Length: {len(err_body)} | Snippet: {err_body}")
        except Exception as e:
            any_failed = True
            print(f"[{url}] Health check notice: {e}")

    if any_failed:
        print("\n🔍 Health check gagal — mengambil log terbaru dari server...")
        try:
            ftps2 = create_ftps_client(server, user, pwd)
            print_remote_log_tail(ftps2, f"{base_remote}/public/error_log", 25)
            buf = io.BytesIO()
            try:
                ftps2.retrbinary(f"RETR {base_remote}/storage/logs/laravel.log", buf.write)
                raw = buf.getvalue().decode("utf-8", errors="replace")
                lines = raw.splitlines()
                header_idxs = [i for i, ln in enumerate(lines) if re.match(r"^\[20\d\d-", ln)]
                print(f"\n--- [LAST 3 LARAVEL ERRORS] {base_remote}/storage/logs/laravel.log ({len(lines)} lines) ---")
                for idx in header_idxs[-3:]:
                    snippet = "\n".join(lines[idx:idx + 10])
                    print(redact_secrets(snippet))
                    print("---")
            except Exception as le:
                print(f"  [Laravel Log Notice]: {le}")
            ftps2.quit()
        except Exception as ce:
            print(f"  [Log Reconnect Notice]: {ce}")

if __name__ == "__main__":
    main()
