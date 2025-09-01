#!/usr/bin/env python3
# auto_setup_tracker.py
# Ubuntu 22.04 one-shot installer for a WebSocket BitTorrent tracker.
# - apt update/upgrade
# - install nginx, certbot, nodejs LTS, pm2
# - generate server.js (bittorrent-tracker@9, ws only + /stats)
# - pm2 service (autostart)
# - nginx reverse-proxy (wss://<domain>/announce, https://<domain>/stats)
# - obtain Let's Encrypt cert + renewal hook
# - ufw allow 80/443 (optional)
# - run post-install tests and print a readiness report

import argparse, os, re, shutil, subprocess, sys, textwrap, time

OK = "\033[92mOK\033[0m"
ERR = "\033[91mERR\033[0m"
INFO = "\033[94mINFO\033[0m"

def run(cmd, check=True, shell=False, capture=False):
    if isinstance(cmd, list):
        print(f"{INFO} $ {' '.join(cmd)}")
    else:
        print(f"{INFO} $ {cmd}")
    try:
        if capture:
            out = subprocess.run(cmd, check=check, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            return out.stdout
        else:
            return subprocess.run(cmd, check=check, shell=shell)
    except subprocess.CalledProcessError as e:
        if capture and e.stdout:
            print(e.stdout)
        print(f"{ERR} command failed with code {e.returncode}")
        if check:
            sys.exit(e.returncode)
        return e

def write(path, content, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(path, mode)
    print(f"{OK} wrote {path}")

def ensure_root():
    if os.geteuid() != 0:
        print(f"{ERR} please run as root (sudo).")
        sys.exit(1)

def domain_ok(d):
    pat = r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[A-Za-z]{2,}$"
    return re.match(pat, d) is not None

def main():
    ensure_root()

    parser = argparse.ArgumentParser(description="Install WS BitTorrent tracker with Nginx+Certbot+PM2 on Ubuntu 22.04")
    parser.add_argument("--domain", required=True, help="FQDN for tracker (e.g., tracker1.api-movie.com)")
    parser.add_argument("--email", default=None, help="Email for Let's Encrypt (optional)")
    parser.add_argument("--dir", default="/opt/p2p-tracker", help="Project directory (default: /opt/p2p-tracker)")
    parser.add_argument("--port", default="8000", help="Local tracker port (default: 8000)")
    parser.add_argument("--skip-ufw", action="store_true", help="Do not configure UFW firewall")
    parser.add_argument("--service-name", default="p2p-tracker", help="PM2 process name (default: p2p-tracker)")
    args = parser.parse_args()

    domain = args.domain.strip()
    if not domain_ok(domain):
        print(f"{ERR} invalid domain: {domain}")
        sys.exit(1)

    project_dir = args.dir
    port = int(args.port)
    svc = args.service_name

    print(f"\n=== Installing tracker for {domain} (port {port}) on Ubuntu 22.04 ===\n")

    # 0) sanity: apt present and OS is Ubuntu 22.04
    if not shutil.which("apt"):
        print(f"{ERR} This script supports apt-based systems only.")
        sys.exit(1)
    # OS check (best-effort)
    try:
        os_release = open("/etc/os-release").read()
        if "Ubuntu" not in os_release or "22.04" not in os_release:
            print(f"{INFO} Non-22.04 detected; continuing anyway (script is tuned for 22.04).")
    except Exception:
        pass

    # 1) apt update/upgrade + packages
    run(["apt", "update"])
    run(["apt", "-y", "upgrade"])
    run(["apt", "-y", "install", "curl", "gnupg", "ca-certificates", "lsb-release", "software-properties-common"])
    run(["apt", "-y", "install", "nginx", "certbot", "python3-certbot-nginx", "build-essential", "ufw"])

    # 2) Node.js LTS (NodeSource)
    run("curl -fsSL https://deb.nodesource.com/setup_lts.x | bash -", shell=True)
    run(["apt", "-y", "install", "nodejs"])
    run(["npm", "i", "-g", "pm2"])

    # 3) Project setup
    os.makedirs(project_dir, exist_ok=True)
    os.chdir(project_dir)

    if not os.path.exists(os.path.join(project_dir, "package.json")):
        run(["npm", "init", "-y"])

    # force v9 for CommonJS .Server
    run(["npm", "remove", "bittorrent-tracker"], check=False)
    run(["npm", "install", "bittorrent-tracker@9"])

    # 4) server.js
    server_js = textwrap.dedent(f"""\
        // server.js - WebSocket tracker (bittorrent-tracker@9)
        process.on('uncaughtException', e => {{ console.error('[uncaught]', e); process.exit(1); }});
        process.on('unhandledRejection', e => {{ console.error('[unhandled]', e); process.exit(1); }});

        const BT   = require('bittorrent-tracker');
        const PORT = process.env.PORT || {port};
        const HOST = process.env.HOST || '127.0.0.1';

        const server = new BT.Server({{
          udp: false,   // Browsers use WebSocket only
          http: false,  // no plain HTTP announce
          ws: true,     // WebSocket tracker
          stats: true,  // expose /stats
          trustProxy: true
        }});

        server.on('error',   e => console.error('[tracker error]', e));
        server.on('warning', w => console.warn('[tracker warn]', w));

        server.listen(PORT, HOST, () => {{
          console.log(`[tracker] ws://${{HOST}}:${{PORT}}/announce (stats: http://${{HOST}}:${{PORT}}/stats)`);
        }});
    """)
    write(os.path.join(project_dir, "server.js"), server_js, 0o644)

    # 5) PM2 run + autostart
    run(["pm2", "delete", svc], check=False)
    run(["pm2", "start", "server.js", "--name", svc])
    run(["pm2", "save"])
    run(["pm2", "startup", "systemd", "-u", "root", "--hp", "/root"])

    # 6) Nginx minimal HTTP config (so certbot can run)
    http_conf = textwrap.dedent(f"""\
        server {{
          listen 80;
          server_name {domain};

          location /.well-known/acme-challenge/ {{
            root /var/www/html;
          }}

          # temporary landing
          location / {{
            return 200 'tracker setup';
            add_header Content-Type text/plain;
          }}
        }}
    """)
    conf_path = f"/etc/nginx/sites-available/{domain}.conf"
    write(conf_path, http_conf, 0o644)

    enabled = f"/etc/nginx/sites-enabled/{domain}.conf"
    if not os.path.islink(enabled):
        try:
            os.remove(enabled)
        except FileNotFoundError:
            pass
        os.symlink(conf_path, enabled)
        print(f"{OK} enabled {domain}.conf")

    run(["nginx", "-t"])
    run(["systemctl", "reload", "nginx"])

    # 7) Certbot
    print(f"\n{INFO} obtaining Let's Encrypt certificate for {domain} ...")
    cert_ok = True
    if args.email:
        cmd = ["certbot", "certonly", "--nginx", "-d", domain, "--agree-tos", "--email", args.email, "--non-interactive"]
    else:
        cmd = ["certbot", "certonly", "--nginx", "-d", domain, "--agree-tos", "--register-unsafely-without-email", "--non-interactive"]
    try:
        run(cmd)
    except SystemExit:
        cert_ok = False
        print(f"{ERR} certbot failed. You can re-run later once DNS/port-80 are ready.")
    except Exception:
        cert_ok = False
        print(f"{ERR} certbot failed. You can re-run later.")

    # 8) Final HTTPS + WS proxy config
    if cert_ok:
        https_conf = textwrap.dedent(f"""\
            # HTTP -> HTTPS
            server {{
              listen 80;
              server_name {domain};

              location /.well-known/acme-challenge/ {{
                root /var/www/html;
              }}
              return 301 https://$host$request_uri;
            }}

            # HTTPS w/ WebSocket proxy
            server {{
              listen 443 ssl http2;
              server_name {domain};

              ssl_certificate     /etc/letsencrypt/live/{domain}/fullchain.pem;
              ssl_certificate_key /etc/letsencrypt/live/{domain}/privkey.pem;

              # WebSocket announce
              location /announce {{
                proxy_pass http://127.0.0.1:{port}/announce;
                proxy_http_version 1.1;
                proxy_set_header Upgrade $http_upgrade;
                proxy_set_header Connection "upgrade";
                proxy_set_header Host $host;
                proxy_set_header X-Real-IP $remote_addr;
                proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
                proxy_read_timeout 3600;
              }}

              # Stats (HTTP)
              location /stats {{
                proxy_pass http://127.0.0.1:{port}/stats;
                proxy_read_timeout 60s;
              }}

              # Health
              location = /health {{
                return 200 'ok';
                add_header Content-Type text/plain;
              }}
            }}
        """)
    else:
        # keep HTTP-only config if cert not ready
        https_conf = http_conf

    write(conf_path, https_conf, 0o644)
    run(["nginx", "-t"])
    run(["systemctl", "reload", "nginx"])

    # 9) Certbot renewal hook
    hook_path = "/etc/letsencrypt/renewal-hooks/post/reload-nginx.sh"
    write(hook_path, "#!/bin/sh\n/usr/sbin/nginx -t && /bin/systemctl reload nginx || true\n", 0o755)

    # 10) UFW firewall
    if not args.skip_ufw:
        try:
            run(["ufw", "allow", "OpenSSH"])
            run(["ufw", "allow", "Nginx Full"])
            run(["ufw", "--force", "enable"])
            run(["ufw", "status"])
        except Exception:
            print(f"{INFO} ufw configuration skipped.")

    # 11) Post-install tests
    print(f"\n=== Running tests ===")

    # 11.1 local /stats
    local_stats_ok = False
    try:
        out = run(["curl", "-fsS", f"http://127.0.0.1:{port}/stats"], capture=True)
        print(out[:500] + ("..." if len(out) > 500 else ""))
        local_stats_ok = True
        print(f"{OK} local /stats reachable")
    except SystemExit:
        print(f"{ERR} local /stats not reachable — check pm2 logs: pm2 logs {svc}")

    # 11.2 WSS /announce handshake (only if cert exists)
    announce_101 = False
    if cert_ok:
        # RFC-correct key (base64 of 16 random bytes)
        try:
            sec = run("dd if=/dev/urandom bs=16 count=1 2>/dev/null | base64", shell=True, capture=True).strip()
        except Exception:
            sec = "dGhlIHNhbXBsZSBub25jZQ=="
        try:
            out = run([
                "curl", "--http1.1", "-i", "-N",
                "-H", f"Host: {domain}",
                "-H", "Connection: Upgrade",
                "-H", "Upgrade: websocket",
                "-H", "Sec-WebSocket-Version: 13",
                "-H", f"Sec-WebSocket-Key: {sec}",
                "-H", f"Origin: https://{domain}",
                f"https://{domain}/announce"
            ], capture=True, check=False)
            text = out if isinstance(out, str) else ""
            print(text.splitlines()[0] if text else "")
            if "101 Switching Protocols" in text:
                announce_101 = True
                print(f"{OK} WSS /announce handshake OK (101)")
            else:
                print(f"{ERR} WSS /announce handshake not 101")
        except Exception as e:
            print(f"{ERR} WSS /announce handshake failed: {e}")
    else:
        print(f"{INFO} skip WSS test (no cert)")

    # 12) Final report
    print("\n=== Report ===")
    print(f" Domain:             {domain}")
    print(f" Project dir:        {project_dir}")
    print(f" PM2 process:        {svc}")
    print(f" Local tracker port: {port}")
    print(f" Local stats:        {'OK' if local_stats_ok else 'FAIL'} (http://127.0.0.1:%d/stats)" % port)
    if cert_ok:
        print(f" TLS cert:           OK (Let's Encrypt)")
        print(f" Public announce:    {'OK (101)' if announce_101 else 'CHECK'} (wss://{domain}/announce)")
        print(f" Public stats:       https://{domain}/stats")
    else:
        print(f" TLS cert:           NOT ISSUED (run certbot later)")
        print(f" Public announce:    (will work after cert) https://{domain}/announce")
        print(f" Public stats:       (will work after cert) https://{domain}/stats")

    print("\n=== Useful commands ===")
    print(f" pm2 ls")
    print(f" pm2 logs {svc} --lines 100")
    print(f" nginx -t && systemctl reload nginx")
    print(f" certbot renew --dry-run")
    print("\nIf using Cloudflare: enable WebSocket and prefer DNS-only for the tracker subdomain.\n")

if __name__ == "__main__":
    main()
