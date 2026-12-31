"""Unit tests for deploy.sh: syntax, posture self-test, a fresh init,
unreachable Docker safety, Cloudflare real-IP fallback & corruption handling,
.deploy.env/CLI precedence, nginx tuning, backup validation, and CDN posture
(DB-free, unprivileged)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SH = REPO_ROOT / "deploy.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash, as deploy.sh does")


def _stage_checkout(tmp_path: Path, name: str = "mayinsa") -> Path:
    d = tmp_path / name
    d.mkdir(parents=True)
    shutil.copy2(DEPLOY_SH, d / "deploy.sh")
    shutil.copy2(REPO_ROOT / ".env.example", d / ".env.example")
    fallback = d / "deploy" / "cdn-realip-fallback"
    fallback.mkdir(parents=True)
    for fn in ("cloudflare-ips-v4.txt", "cloudflare-ips-v6.txt"):
        shutil.copy2(REPO_ROOT / "deploy" / "cdn-realip-fallback" / fn, fallback / fn)
    for part in (REPO_ROOT / "deploy").glob("*.sh"):
        shutil.copy2(part, d / "deploy" / part.name)
    return d


def _docker_stub(tmp_path: Path, volumes: list[str], *, reachable: bool = True) -> Path:
    bin_dir = tmp_path / "stub_bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "docker"
    known = " ".join(volumes)
    info_rc = 0 if reachable else 1
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'[ "$1" = "info" ] && exit {info_rc}\n'
        f'for v in {known}; do [ "$1 $2 $3" = "volume inspect $v" ] && exit 0; done\n'
        "exit 1\n",
        encoding="utf-8",
        newline="\n",
    )
    stub.chmod(0o755)
    return bin_dir


def _run_deploy_fn(checkout: Path, body: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["DEPLOY_LOG"] = str(checkout / "deploy.log")
    env["STATE_DIR"] = (checkout / "state").as_posix()  # never the computer's own /var/lib
    if env_extra:
        env.update(env_extra)
    script = (
        f'set -Eeuo pipefail\n'
        f'cd "{checkout.as_posix()}"\n'
        f'source <(sed \'s|^SCRIPTS_DIR=.*|SCRIPTS_DIR="{checkout.as_posix()}"|; /^main "\\$@"/d\' deploy.sh)\n'
        f'{body}\n'
    )
    return subprocess.run([BASH, "-c", script], cwd=checkout, env=env, capture_output=True, text=True, timeout=60)


def test_deploy_sh_syntax_and_self_test():
    r_syn = subprocess.run([BASH, "-n", str(DEPLOY_SH)], capture_output=True, text=True, timeout=30)
    assert r_syn.returncode == 0, r_syn.stderr

    r_self = subprocess.run(
        [BASH, str(DEPLOY_SH), "--self-test"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=240,  # against a hang; it starts a few hundred programs, slow on a busy Windows
    )
    assert r_self.returncode == 0, r_self.stdout + r_self.stderr
    assert "deploy.sh self-test PASSED" in r_self.stdout


def test_fresh_init_generates_strong_secrets_and_db_creds_idempotently(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    stub = _docker_stub(tmp_path, [])
    env = dict(os.environ)
    env["PATH"] = str(stub) + os.pathsep + env["PATH"]
    env["DEPLOY_LOG"] = str(tmp_path / "deploy.log")

    r1 = subprocess.run([BASH, "deploy.sh", "init"], cwd=checkout, env=env, capture_output=True, text=True, timeout=60)
    assert r1.returncode == 0, r1.stdout + r1.stderr

    env_text = (checkout / ".env").read_text(encoding="utf-8")
    parsed = {}
    for line in env_text.splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            parsed[k] = v

    assert len(parsed["API_TOKEN"]) >= 32
    assert len(parsed["JWT_SECRET"]) >= 32
    assert parsed["API_TOKEN"] != parsed["JWT_SECRET"]
    assert len(parsed["DB_PASSWORD"]) >= 32
    assert parsed["DB_PASSWORD"] != "mayinsa"
    assert parsed["DB_USER"] == "mayinsa"
    assert parsed["DB_NAME"] == "mayinsa"
    assert parsed["DB_VOLUME"] == "mayinsa_pgdata"
    assert parsed["DATABASE_URL"] == f"postgresql://mayinsa:{parsed['DB_PASSWORD']}@db:5432/mayinsa"

    # Second init is idempotent and preserves every generated secret
    r2 = subprocess.run([BASH, "deploy.sh", "init"], cwd=checkout, env=env, capture_output=True, text=True, timeout=60)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert (checkout / ".env").read_text(encoding="utf-8") == env_text


def test_init_with_unreachable_docker_skips_db_pinning_safely(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    (checkout / ".env").write_text("DOMAIN=old.example\nDATABASE_URL=\n", encoding="utf-8", newline="\n")
    stub = _docker_stub(tmp_path, ["mayinsa_pgdata"], reachable=False)
    env = dict(os.environ)
    env["PATH"] = str(stub) + os.pathsep + env["PATH"]
    env["DEPLOY_LOG"] = str(tmp_path / "deploy.log")

    r = subprocess.run([BASH, "deploy.sh", "init"], cwd=checkout, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "docker daemon unreachable during init" in r.stderr
    after = (checkout / ".env").read_text(encoding="utf-8")
    assert "DB_VOLUME=" not in after
    assert "DB_PASSWORD=" not in after


def test_external_database_url_init_does_not_overwrite_db_creds(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    (checkout / ".env").write_text(
        'DATABASE_URL="postgresql://ext:secret@db.internal:5432/mem"\nAPI_TOKEN="tok"\nJWT_SECRET="jwt"\n',
        encoding="utf-8",
        newline="\n",
    )
    stub = _docker_stub(tmp_path, [])
    env = dict(os.environ)
    env["PATH"] = str(stub) + os.pathsep + env["PATH"]
    env["DEPLOY_LOG"] = str(tmp_path / "deploy.log")

    r = subprocess.run([BASH, "deploy.sh", "init"], cwd=checkout, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    after = (checkout / ".env").read_text(encoding="utf-8")
    assert 'DATABASE_URL="postgresql://ext:secret@db.internal:5432/mem"\n' in after
    assert "DB_VOLUME=" not in after
    assert "DB_PASSWORD=" not in after


def test_cloudflare_realip_fallback_handles_corrupt_html_and_preserves_v6(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    # Stub curl returning HTML error page (HTTP 200 with zero CIDRs)
    bin_dir = tmp_path / "curl_bin"
    bin_dir.mkdir()
    curl_stub = bin_dir / "curl"
    curl_stub.write_text("#!/usr/bin/env bash\necho '<html>challenge</html>'\n", encoding="utf-8", newline="\n")
    curl_stub.chmod(0o755)

    realip_out = tmp_path / "realip.conf"
    r = _run_deploy_fn(
        checkout,
        f'CF_REALIP_CONF="{realip_out.as_posix()}"\nupdate_cloudflare_realip\ncat "$CF_REALIP_CONF"',
        env_extra={"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "set_real_ip_from 104.16.0.0/13;" in r.stdout
    assert "set_real_ip_from 2400:cb00::/32;" in r.stdout
    assert "real_ip_header CF-Connecting-IP;" in r.stdout


def test_deploy_env_site_name_and_cli_override_precedence(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    (checkout / ".deploy.env").write_text(
        "SITE_NAME=customapp\nNO_CACHE=yes\nSKIP_FIREWALL=0\n",
        encoding="utf-8",
        newline="\n",
    )
    r = _run_deploy_fn(
        checkout,
        'parse_args --cached\nprintf "SITE=%s STATE=%s NOCACHE=%s FW=%s\\n" "$SITE_NAME" "$STATE_DIR" "$NO_CACHE" "$SKIP_FIREWALL"',
        env_extra={"SKIP_FIREWALL": "1", "STATE_DIR": ""},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SITE=customapp STATE=/var/lib/customapp NOCACHE=no FW=1" in r.stdout


def test_tune_nginx_limits_ignores_commented_directives(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    nginx_conf = tmp_path / "nginx.conf"
    nginx_conf.write_text(
        "# worker_rlimit_nofile 65536;\n"
        "worker_rlimit_nofile 16384;\n"
        "events {\n"
        "    # worker_connections 512;\n"
        "    worker_connections 4096;\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    before = nginx_conf.read_text(encoding="utf-8")
    r = _run_deploy_fn(
        checkout,
        f'NGINX_CONF="{nginx_conf.as_posix()}"\ntune_nginx_limits',
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert nginx_conf.read_text(encoding="utf-8") == before


def test_a_deploy_waits_out_the_restart_of_a_database_being_set_up(tmp_path):
    """Docker calls it healthy while it still answers only inside its container."""
    checkout = _stage_checkout(tmp_path, "mayinsa")
    asked = tmp_path / "asked"
    r = _run_deploy_fn(
        checkout,
        "sleep() { :; }\n"
        "dc_stub() {\n"
        '  if [ "$1" = "ps" ]; then echo healthy; return 0; fi\n'
        f'  echo "$*" >> "{asked.as_posix()}"; [ "$(wc -l < "{asked.as_posix()}")" -ge 3 ]\n'
        "}\n"
        "wait_for_db dc_stub && echo ready",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ready" in r.stdout
    assert asked.read_text(encoding="utf-8").splitlines() == ["exec -T db pg_isready -q -h 127.0.0.1"] * 3


def test_backup_bundled_db_rejects_unhealthy_status_in_strict_mode(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    bin_dir = tmp_path / "dc_bin"
    bin_dir.mkdir()
    fake_dc = bin_dir / "fakedc"
    fake_dc.write_text("#!/usr/bin/env bash\necho unhealthy\n", encoding="utf-8", newline="\n")
    fake_dc.chmod(0o755)
    # Also ensure docker command exists in PATH
    fake_docker = bin_dir / "docker"
    fake_docker.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
    fake_docker.chmod(0o755)

    r = _run_deploy_fn(
        checkout,
        f'backup_bundled_db "{fake_dc.as_posix()}" daily strict',
        env_extra={"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]},
    )
    assert r.returncode != 0
    assert "not healthy" in r.stderr


def test_detect_cdn_posture_treats_loopback_hosts_entry_as_unknown(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    realip = tmp_path / "realip.conf"
    realip.write_text("set_real_ip_from 104.16.0.0/13;\n", encoding="utf-8", newline="\n")
    r = _run_deploy_fn(
        checkout,
        f'DOMAIN="mayinsa.com"\n'
        f'CF_REALIP_CONF="{realip.as_posix()}"\n'
        '_resolve_public_domain_ips() { echo ""; }\n'
        'detect_cdn_posture\n'
        'echo "POSTURE=$CDN_POSTURE BEHIND=$BEHIND_CF"',
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "POSTURE=unknown BEHIND=no" in r.stdout


def test_retry_reports_the_failure_of_its_last_attempt(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    r = _run_deploy_fn(checkout, "retry 2 0 -- false || echo \"failed with $?\"\n"
                                 "tries=0; second() { tries=$((tries + 1)); [ $tries -eq 2 ]; }\n"
                                 "retry 3 0 -- second && echo \"worked on try $tries\"")
    assert "failed with 1" in r.stdout and "worked on try 2" in r.stdout, r.stdout + r.stderr


def test_warnings_are_still_heard_after_the_deploy_script_replaced_itself():
    script = (REPO_ROOT / "deploy.sh").read_text(encoding="utf-8")
    assert not re.search(r"^\s*exec [^\n{]*2>/dev/null", script, re.M)


def test_restore_test_creates_scratch_db_outside_transaction_block(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    backup_dir = checkout / "backups"
    backup_dir.mkdir()
    dump = backup_dir / "daily-20261214.sql"
    dump.write_text("-- PostgreSQL database dump complete\n", encoding="utf-8", newline="\n")
    psql_log = tmp_path / "psql.log"
    r = _run_deploy_fn(
        checkout,
        f'BACKUP_DIR="{backup_dir.as_posix()}"\n'
        'dc_stub() {\n'
        '  if [ "$1" = "ps" ]; then echo "healthy"; return 0; fi\n'
        '  if [ "$1" = "exec" ]; then\n'
        '    shift; shift; shift\n'  # drop exec -T db
        f'    printf "psql:%s\\n" "$*" >> "{psql_log.as_posix()}"\n'
        '    if echo "$*" | grep -Fq "DROP DATABASE IF EXISTS" && echo "$*" | grep -Fq "CREATE DATABASE"; then\n'
        '      echo "ERROR: DROP DATABASE cannot run inside a transaction block" >&2\n'
        '      return 1\n'
        '    fi\n'
        '    echo "10"\n'
        '    return 0\n'
        '  fi\n'
        '  return 1\n'
        '}\n'
        'docker() { :; }\n'
        'restore_test_bundled_db dc_stub',
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "restore-test PASSED: memories=10, migrations=10, users=10, projects=10, rows in all=10" in r.stdout
    logged = psql_log.read_text(encoding="utf-8")
    assert "CREATE DATABASE" in logged


def test_backup_bundled_db_prepends_mayinsa_rls_bootstrap(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    backup_dir = checkout / "backups"
    bin_dir = tmp_path / "dc_bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    fake_docker.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
    fake_docker.chmod(0o755)

    r = _run_deploy_fn(
        checkout,
        f'BACKUP_DIR="{backup_dir.as_posix()}"\n'
        'dc_stub() {\n'
        '  if [ "$1" = "ps" ]; then echo "healthy"; return 0; fi\n'
        '  if [ "$1" = "exec" ]; then\n'
        '    echo "-- mock pg_dump header"\n'
        '    echo "CREATE TABLE t(id int);"\n'
        '    echo "-- PostgreSQL database dump complete"\n'
        '    return 0\n'
        '  fi\n'
        '  return 1\n'
        '}\n'
        'backup_bundled_db dc_stub daily strict',
        env_extra={"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    dumps = list(backup_dir.glob("daily-*.sql"))
    assert len(dumps) == 1
    content = dumps[0].read_text(encoding="utf-8")
    assert "CREATE ROLE mayinsa_rls NOLOGIN NOBYPASSRLS" in content
    assert content.index("mayinsa_rls") < content.index("-- mock pg_dump header")


def test_restore_test_drops_scratch_db_on_failure_and_requires_migrations(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    backup_dir = checkout / "backups"
    backup_dir.mkdir()
    (backup_dir / "daily-20261214.sql").write_text("-- PostgreSQL database dump complete\n",
                                                    encoding="utf-8", newline="\n")
    psql_log = tmp_path / "psql.log"
    r = _run_deploy_fn(
        checkout,
        f'BACKUP_DIR="{backup_dir.as_posix()}"\n'
        'dc_stub() {\n'
        '  if [ "$1" = "ps" ]; then echo "healthy"; return 0; fi\n'
        '  if [ "$1" = "exec" ]; then\n'
        '    shift; shift; shift\n'
        f'    printf "%s\\n" "$*" >> "{psql_log.as_posix()}"\n'
        '    case "$*" in\n'
        '      *fg_migrations*) echo "0" ;;\n'
        '      *fg_*) echo "5" ;;\n'
        '    esac\n'
        '    return 0\n'
        '  fi\n'
        '  return 1\n'
        '}\n'
        'docker() { :; }\n'
        'restore_test_bundled_db dc_stub',
    )
    assert r.returncode != 0
    logged = psql_log.read_text(encoding="utf-8")
    assert logged.splitlines()[-1].startswith("psql -U mayinsa -d postgres -c DROP DATABASE IF EXISTS mayinsa_restore_test_")


def test_nginx_forwarded_for_remote_addr_and_permissions_policy(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    r = _run_deploy_fn(
        checkout,
        'TLS_MODE="origin"\n'
        'DOMAIN="app.mayinsa.com"\n'
        'render_vhost full',
    )
    assert r.returncode == 0, r.stdout + r.stderr
    app_vhost = r.stdout
    assert any(
        " ".join(line.split()) == "proxy_set_header X-Forwarded-For $remote_addr;"
        for line in app_vhost.splitlines()
    )
    assert "$proxy_add_x_forwarded_for" not in app_vhost
    assert 'Permissions-Policy "camera=(), microphone=(), geolocation=()"' in app_vhost


def test_refresh_edge_and_cdn_posture_handle_unset_domain(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    r = _run_deploy_fn(
        checkout,
        'unset DOMAIN || true\n'
        'getent() { return 1; }\n'
        'detect_cdn_posture\n'
        'echo "posture=$?"\n'
        '_resolve_public_domain_ips >/dev/null 2>&1 || echo "resolved=empty"\n'
        'refresh_edge >/dev/null 2>&1 || true',
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "unbound variable" not in r.stderr


def test_restore_test_prefers_daily_over_newer_pre_migrate_and_entrypoint_validation(tmp_path):
    checkout = _stage_checkout(tmp_path, "mayinsa")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    daily = backup_dir / "daily-20261201-030000.sql"
    pre = backup_dir / "pre-migrate-20261210-120000.sql"
    daily.write_text("-- daily\n", encoding="utf-8", newline="\n")
    pre.write_text("-- pre\n", encoding="utf-8", newline="\n")
    import os
    os.utime(daily, (1700000000, 1700000000))
    os.utime(pre, (1800000000, 1800000000))

    picked_log = tmp_path / "picked.txt"
    r = _run_deploy_fn(
        checkout,
        f'BACKUP_DIR="{backup_dir.as_posix()}"\n'
        'dc_stub() {\n'
        '  if [ "$1" = "ps" ]; then echo "healthy"; return 0; fi\n'
        '  if [ "$1" = "exec" ]; then\n'
        '    shift; shift; shift\n'
        '    case "$*" in\n'
        '      *fg_migrations*) echo "18" ;;\n'
        '      *fg_*) echo "3" ;;\n'
        '      *query_to_xml*) echo "fg_memories 3" ;;\n'
        '    esac\n'
        '    return 0\n'
        '  fi\n'
        '  return 1\n'
        '}\n'
        'docker() { :; }\n'
        'psql_feed() { :; }\n'
        f'restore_test_bundled_db dc_stub >"{picked_log.as_posix()}" 2>&1',
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "daily-20261201-030000.sql" in picked_log.read_text(encoding="utf-8")

    # Also verify entrypoint.sh worker/JWT/OAUTH_ENABLED guards statically + via bash syntax
    from pathlib import Path
    entry = (Path(__file__).resolve().parents[2] / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert 'case "${workers}" in' in entry
    assert "tr '[:upper:]' '[:lower:]'" in entry
    assert 'upsert_env_var UVICORN_WORKERS "2"' in (checkout / "deploy.sh").read_text(encoding="utf-8")


def test_visits_are_logged_without_what_an_address_can_give_away(tmp_path):
    checkout = _stage_checkout(tmp_path)
    r = _run_deploy_fn(checkout, 'DOMAIN="app.x.test"\nWWW_DOMAIN="www.x.test"\nTLS_MODE="origin"\nrender_vhost full')
    assert r.returncode == 0, r.stderr
    (form,) = [line for line in r.stdout.splitlines() if line.startswith("log_format mayinsa_visits")]
    for whole in ("$request ", '$request"', "$request_uri", "$uri", "$args", "$http_referer"):
        assert whole not in form, "a password link's secret would be kept"
    for block in r.stdout.split("\nserver {")[1:]:
        if "server_name _;" in block:
            continue  # strangers asking for no site of ours
        assert block.count("access_log /var/log/nginx/mayinsa.log mayinsa_visits;") == 1, block[:200]
        assert block.count("mayinsa-error.log crit;") == 1


def test_the_one_who_waits_waits_longer_than_the_one_who_works(tmp_path):
    """The database gives up first, then the web server: the other way round, the visitor is
    sent away while the work goes on, and asks again."""
    from mayinsa.config import load_settings
    from mayinsa.db import CONNECT_SECONDS

    settings = load_settings()
    r = _run_deploy_fn(_stage_checkout(tmp_path), "render_proxy_locations")
    web = [int(s) for s in re.findall(r"proxy_read_timeout (\d+)s", r.stdout)]
    assert len(web) == 2
    assert settings.lock_timeout_ms < settings.statement_timeout_ms < settings.idle_tx_timeout_ms
    assert CONNECT_SECONDS + settings.statement_timeout_ms / 1000 < min(web)


@pytest.mark.parametrize("settings, warned", [
    ("UVICORN_WORKERS=2", False), ("UVICORN_WORKERS=4", True),
    ("UVICORN_WORKERS=4 PG_MAX_CONNECTIONS=200", False), ("UVICORN_WORKERS=4 MAX_WORKERS=5", False),
    ("UVICORN_WORKERS=4 ELSEWHERE=1", False),
])
def test_a_deploy_says_when_the_database_cannot_take_both_releases(tmp_path, settings, warned):
    checkout = _stage_checkout(tmp_path)
    (tmp_path / "meminfo").write_text("MemTotal: 8000000 kB\n", encoding="utf-8")
    if "ELSEWHERE" in settings:  # somebody else's database: its limits are not ours to know
        (checkout / ".env").write_text("DATABASE_URL=postgresql://u:p@far:5432/d\n", encoding="utf-8")
    r = _run_deploy_fn(checkout, f'MEMINFO="{(tmp_path / "meminfo").as_posix()}"; {settings.replace(" ", "; ")}\n'
                                 'check_connections')
    assert r.returncode == 0, r.stderr
    assert ("raise PG_MAX_CONNECTIONS" in r.stdout + r.stderr) is warned
