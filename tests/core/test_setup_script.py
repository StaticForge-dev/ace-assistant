"""M5: deploy/vps/setup.sh keeps PLAN §12's server rules. Static checks plus the real bash check functions
run against stubbed ufw/dpkg/tailscale (the real run happens on the VPS)."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "vps" / "setup.sh"
TEXT = SCRIPT.read_text("utf-8")


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("kein bash")
    return bash


def _function(name: str) -> str:
    return TEXT.split(f"\n{name}() {{", 1)[1].split("\n}\n", 1)[0]


def test_the_script_is_valid_bash_with_unix_line_endings() -> None:
    assert b"\r\n" not in SCRIPT.read_bytes()
    subprocess.run([_bash(), "-n", str(SCRIPT)], check=True)


def test_nothing_from_the_net_is_piped_into_a_shell() -> None:
    assert not re.search(r"curl[^\n|]*\|\s*(sudo\s+)?(ba)?sh", TEXT)
    assert "pkgs.tailscale.com/stable/ubuntu" in TEXT  # signed apt repo instead


def test_the_service_runs_unprivileged_on_the_tailscale_ip_only() -> None:
    unit = TEXT.split('cat >"$UNIT" <<EOF', 1)[1].split("\nEOF", 1)[0]
    for line in ("User=ace", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
                 "ReadWritePaths=$DATA", "LOGURU_DIAGNOSE=NO"):  # fmt: skip
        assert line in unit
    assert "--host \\${ACE_TAILSCALE_IP}" in unit
    assert "--package ace-core" in TEXT and "--frozen" in TEXT


def test_no_subscription_logins_or_snapshots_on_the_server() -> None:
    code = " ".join(line for line in TEXT.lower().splitlines() if not line.lstrip().startswith("#"))
    assert "claude" not in code and "codex" not in code and "snapshot" not in code


# --- the lock check: an allowlist over `ufw status verbose` + untouched base rules ---------------------

HEAD = """Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), deny (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
"""
OURS = """Anywhere on tailscale0     ALLOW IN    Anywhere
Anywhere (v6) on tailscale0 ALLOW IN    Anywhere (v6)
"""
LOCKED = HEAD + OURS
OPEN = HEAD + OURS + "22/tcp                     ALLOW IN    Anywhere                   # SSH\n"
LIMITED = HEAD + OURS + "22/tcp (v6)                LIMIT IN    Anywhere (v6)\n"
OTHER_PORT = HEAD + OURS + "8770 on eth0               ALLOW IN    203.0.113.0/24\n"
INACTIVE = LOCKED.replace("Status: active", "Status: inactive")
OPEN_DEFAULT = LOCKED.replace("Default: deny (incoming)", "Default: allow (incoming)")
NO_RULES = HEAD
COMMENTED = HEAD + OURS.replace("Anywhere\n", "Anywhere                   # Tailnet\n", 1)
COMMENTED_BAD = (
    HEAD + OURS + "22/tcp                     ALLOW IN    Anywhere                   # tailscale0\n"
)
RULE_FILES = ("before.rules", "before6.rules", "after.rules", "after6.rules")
CHECKS = ("firewall_locked", "base_rules_untouched", "user_rules_only_ours", "kernel_input_only_ufw",
          "ts_input_only_tailnet")  # fmt: skip
ACCEPT_22 = "-A ufw-before-input -p tcp --dport 22 -j ACCEPT\n"


def ipv6(text: str) -> str:
    """ufw's IPv6 files and chains are named ufw6-* (seen on the real server 2026-10-17)."""
    return text.replace("ufw-", "ufw6-")


#: what ufw 0.36 writes for `ufw allow in on tailscale0` (user.rules; user6.rules: the same with ufw6-*)
USER_RULES = """*filter
:ufw-user-input - [0:0]
:ufw-user-output - [0:0]
:ufw-user-forward - [0:0]
:ufw-user-limit - [0:0]
:ufw-user-limit-accept - [0:0]
### RULES ###

### tuple ### allow any any 0.0.0.0/0 any 0.0.0.0/0 in_tailscale0
-A ufw-user-input -i tailscale0 -j ACCEPT

### END RULES ###

### LOGGING ###
-A ufw-after-logging-input -j LOG --log-prefix "[UFW BLOCK] " -m limit --limit 3/min --limit-burst 10
-I ufw-logging-deny -m conntrack --ctstate INVALID -j RETURN -m limit --limit 3/min --limit-burst 10
-A ufw-logging-deny -j LOG --log-prefix "[UFW BLOCK] " -m limit --limit 3/min --limit-burst 10
-A ufw-logging-allow -j LOG --log-prefix "[UFW ALLOW] " -m limit --limit 3/min --limit-burst 10
### END LOGGING ###

### RATE LIMITING ###
-A ufw-user-limit -m limit --limit 3/minute -j LOG --log-prefix "[UFW LIMIT BLOCK] "
-A ufw-user-limit -j REJECT
-A ufw-user-limit-accept -j ACCEPT
### END RATE LIMITING ###
COMMIT
"""
KERNEL_INPUT = """-P INPUT DROP
-A INPUT -j ts-input
-A INPUT -j ufw-before-logging-input
-A INPUT -j ufw-before-input
-A INPUT -j ufw-after-input
"""
TS_INPUT = """-N ts-input
-A ts-input -s 100.101.1.1/32 -i lo -j ACCEPT
-A ts-input -s 100.115.92.0/23 ! -i tailscale0 -j RETURN
-A ts-input -s 100.64.0.0/10 ! -i tailscale0 -j DROP
-A ts-input -i tailscale0 -j ACCEPT
-A ts-input -p udp -m udp --dport 41641 -j ACCEPT
"""


def _locked(
    status: str,
    code: int = 0,
    *,
    verify: str = "",
    verify_rc: int = 0,
    installed: str = "install ok installed",
    tamper: dict[str, str | None] | None = None,
    kernel_input: str = KERNEL_INPUT,
    ts_input: str = TS_INPUT,
) -> bool:
    """Run the real check functions under set -euo pipefail, with stubbed ufw/dpkg/iptables and real files."""
    ours = TEXT.split("\nOURS='", 1)[1].split("'\n", 1)[0]
    accepts = TEXT.split("\nUSER_ACCEPTS='", 1)[1].split("'\n", 1)[0]
    functions = "".join(f"{name}() {{{_function(name)}\n}}\n" for name in CHECKS)
    with tempfile.TemporaryDirectory() as tmp:
        share, etc = Path(tmp) / "share", Path(tmp) / "etc"
        share.mkdir()
        etc.mkdir()
        for name in (*RULE_FILES, "before.init", "after.init"):
            (share / name).write_text(f"# package {name}\n", "utf-8", newline="\n")
            if name in RULE_FILES:
                (etc / name).write_text(f"# package {name}\n", "utf-8", newline="\n")
        (etc / "user.rules").write_text(USER_RULES, "utf-8", newline="\n")
        (etc / "user6.rules").write_text(ipv6(USER_RULES), "utf-8", newline="\n")  # ufw6-* (real server)
        (Path(tmp) / "input").write_text(kernel_input, "utf-8", newline="\n")
        (Path(tmp) / "input6").write_text(ipv6(kernel_input), "utf-8", newline="\n")
        (Path(tmp) / "ts").write_text(ts_input, "utf-8", newline="\n")
        tables = (
            f'iptables() {{ case "$2" in INPUT) cat "{Path(tmp).as_posix()}/input" ;; '
            f'ts-input) cat "{Path(tmp).as_posix()}/ts" ;; *) return 1 ;; esac; }}\n'
            f'ip6tables() {{ case "$2" in INPUT) cat "{Path(tmp).as_posix()}/input6" ;; '
            f'ts-input) cat "{Path(tmp).as_posix()}/ts" ;; *) return 1 ;; esac; }}\n'
        )
        for name, content in (tamper or {}).items():
            if content is None:
                (etc / name).unlink(missing_ok=True)
            else:
                (etc / name).write_text(content, "utf-8", newline="\n")
        verify = verify.replace("/usr/share/ufw/", f"{share.as_posix()}/")  # dpkg names the real template
        script = (
            "set -euo pipefail\n"
            f"UFW_SHARE='{share.as_posix()}'\nUFW_ETC='{etc.as_posix()}'\n"
            f"ufw() {{ cat <<'UFW'\n{status}UFW\nreturn {code}; }}\n"
            f"dpkg() {{ printf '%s' '{verify}'; return {verify_rc}; }}\n"
            f"dpkg-query() {{ printf '%s' '{installed}'; }}\n"
            f"{tables}OURS='{ours}'\nUSER_ACCEPTS='{accepts}'\n{functions}firewall_locked"
        )
        found = subprocess.run([_bash(), "-c", script], check=False, capture_output=True, text=True)
    return found.returncode == 0


@pytest.mark.parametrize(
    ("status", "code", "locked"),
    [(LOCKED, 0, True), (OPEN, 0, False), (LIMITED, 0, False), (OTHER_PORT, 0, False), (INACTIVE, 0, False),
     (OPEN_DEFAULT, 0, False), (NO_RULES, 0, False), ("", 1, False), (LOCKED, 1, False),
     (COMMENTED, 0, True), (COMMENTED_BAD, 0, False)],
)  # fmt: skip
def test_the_lock_check_is_an_allowlist_that_fails_closed(status: str, code: int, locked: bool) -> None:
    assert _locked(status, code) is locked


@pytest.mark.parametrize(
    ("kwargs", "locked"),
    [({}, True),
     ({"tamper": {"before.rules": ACCEPT_22}}, False),  # Codex round 5: the live copy is not dpkg-tracked
     ({"tamper": {"after6.rules": ACCEPT_22}}, False),
     ({"tamper": {"before6.rules": None}}, False),  # a missing rule file is no proof
     ({"tamper": {"before.init": "iptables -I INPUT -p tcp --dport 22 -j ACCEPT\n"}}, False),
     ({"tamper": {"after.init": "# package after.init\n"}}, True),  # the package's own hook
     ({"verify": "??5??????    /usr/share/ufw/before.rules", "verify_rc": 1}, False),  # template changed
     ({"verify": "??5??????  c /etc/default/ufw", "verify_rc": 1}, False),
     ({"verify": "??5??????  c /etc/ufw/ufw.conf", "verify_rc": 1}, True),  # enabled=yes is ours
     ({"verify": "", "verify_rc": 2}, False),  # dpkg failed to run
     ({"verify": "dpkg: error: kaputt", "verify_rc": 1}, False),
     ({"installed": "deinstall ok config-files"}, False)],
)  # fmt: skip
def test_rules_ufw_status_cannot_show_must_be_the_package_defaults(kwargs: dict, locked: bool) -> None:
    assert _locked(LOCKED, **kwargs) is locked


HIDDEN_22 = USER_RULES.replace(
    "### END RULES ###", "-A ufw-user-input -p tcp --dport 22 -j ACCEPT\n### END RULES ###"
)  # an ACCEPT without "### tuple ###" metadata: `ufw status` does not show it (Codex round 6)
TAILNET = "-A ufw-user-input -i tailscale0 -j ACCEPT"
VIA_LIMIT = USER_RULES.replace(TAILNET, "-A ufw-user-input -i tailscale0 -j ufw-user-limit-accept")
SIDE_JUMP = USER_RULES + "-A ufw-after-logging-input -j ufw-user-limit-accept\n"
FAKE_TARGET = (
    USER_RULES + '-A ufw-after-logging-input -m comment --comment "-j DROP " -j ACCEPT\n'
)  # Codex r7
FAKE_PREFIX = USER_RULES + '-A ufw-logging-deny -j LOG --log-prefix "x -j DROP" -j ACCEPT\n'
GOTO = USER_RULES + "-A ufw-after-logging-input -g ufw-user-limit-accept\n"
TABBED = USER_RULES + '-A ufw-after-logging-input -m comment --comment "x -j DROP " -j\tACCEPT\n'  # Codex r8
INDENTED = USER_RULES + " -A ufw-user-input -p tcp --dport 22 -j ACCEPT\n"  # Codex r8
GLUED = USER_RULES + "-A ufw-after-logging-input -jACCEPT\n"
ABBREVIATED = USER_RULES + "-A ufw-after-logging-input --ju ACCEPT\n"
STRANGE_LINE = USER_RULES + "-N sneaky\n"


@pytest.mark.parametrize(
    ("kwargs", "locked"),
    [({"tamper": {"user.rules": HIDDEN_22}}, False),
     ({"tamper": {"user6.rules": ipv6(HIDDEN_22.replace("0.0.0.0/0", "::/0"))}}, False),
     ({"tamper": {"user.rules": VIA_LIMIT}}, False),
     ({"tamper": {"user.rules": SIDE_JUMP}}, False),
     ({"tamper": {"user.rules": FAKE_TARGET}}, False),
     ({"tamper": {"user6.rules": ipv6(FAKE_TARGET)}}, False),
     ({"tamper": {"user.rules": FAKE_PREFIX}}, False),
     ({"tamper": {"user.rules": GOTO}}, False),
     ({"tamper": {"user.rules": TABBED}}, False),
     ({"tamper": {"user6.rules": ipv6(TABBED)}}, False),
     ({"tamper": {"user.rules": INDENTED}}, False),
     ({"tamper": {"user6.rules": ipv6(INDENTED)}}, False),
     ({"tamper": {"user.rules": GLUED}}, False),
     ({"tamper": {"user.rules": ABBREVIATED}}, False),
     ({"tamper": {"user.rules": STRANGE_LINE}}, False),
     ({"ts_input": TS_INPUT + "-A ts-input -p udp -m udp --dport 53 -j ACCEPT\n"}, False),
     ({"tamper": {"user.rules": USER_RULES + "-I INPUT -p tcp --dport 22 -j ACCEPT\n"}}, False),
     ({"tamper": {"user.rules": USER_RULES.replace(TAILNET + "\n", "")}}, False),
     ({"tamper": {"user6.rules": None}}, False),
     ({"kernel_input": KERNEL_INPUT + "-A INPUT -p tcp --dport 22 -j ACCEPT\n"}, False),
     ({"kernel_input": KERNEL_INPUT.replace("-P INPUT DROP", "-P INPUT ACCEPT")}, False),
     ({"kernel_input": KERNEL_INPUT + "-A INPUT -j DOCKER-USER\n"}, False),
     ({"ts_input": TS_INPUT + "-A ts-input -p tcp --dport 22 -j ACCEPT\n"}, False),
     ({"ts_input": TS_INPUT + "-A ts-input -i eth0 -j ACCEPT\n"}, False)],
)  # fmt: skip
def test_hidden_user_rules_and_live_kernel_rules_are_checked_too(kwargs: dict, locked: bool) -> None:
    assert _locked(LOCKED, **kwargs) is locked


def test_maintenance_starts_with_the_core_stopped() -> None:
    install = TEXT.split("  install)", 1)[1].split("\n    ;;\n", 1)[0]
    lock = TEXT.split("  lock)", 1)[1].split("\n    ;;\n", 1)[0]
    for branch in (install, lock):  # the very first command — before any check that can exit (Codex r7)
        assert branch.lstrip().startswith("stop_core")
    stop = _function("stop_core")
    assert 'rm -f "$LOCKED" || true' in stop and "systemctl disable --now ace-core" in stop
    assert "systemctl restart ace-core" not in TEXT  # only `enable --now` after a passed check


def test_a_failed_check_stops_the_core_and_forgets_the_lock() -> None:
    stop = _function("refuse_and_stop")
    assert stop.index('rm -f "$LOCKED"') < stop.index("systemctl disable --now ace-core") < stop.index("die")
    assert TEXT.count("firewall_locked || refuse_and_stop") == 2


@pytest.mark.parametrize(
    ("connection", "ips", "ok"),
    [("100.90.1.2 51000 100.101.1.1 22", "100.101.1.1\nfd7a:115c:a1e0::1", True),
     ("fd7a:115c:a1e0::9 51000 fd7a:115c:a1e0::1 22", "100.101.1.1\nfd7a:115c:a1e0::1", True),
     ("100.90.1.2 51000 203.0.113.5 22", "100.101.1.1", False),  # client looks tailnet, server is public
     ("203.0.113.9 51000 203.0.113.5 22", "100.101.1.1", False),
     ("", "100.101.1.1", False),
     ("100.90.1.2 51000 100.101.1.10 22", "100.101.1.1", False)],  # prefix of an own address is not it
)  # fmt: skip
def test_lock_needs_a_session_that_reached_this_servers_tailscale_address(
    connection: str, ips: str, ok: bool
) -> None:
    script = (
        "set -euo pipefail\n"
        f"tailscale() {{ cat <<'IPS'\n{ips}\nIPS\n}}\nexport SSH_CONNECTION='{connection}'\n"
        f"tailnet_session() {{{_function('tailnet_session')}\n}}\ntailnet_session"
    )
    found = subprocess.run([_bash(), "-c", script], check=False)
    assert (found.returncode == 0) is ok


def test_lock_order_and_install_never_reopens_ssh_after_it() -> None:
    assert TEXT.index("ufw allow in on tailscale0") < TEXT.index("ufw default deny incoming")  # rules first
    assert "0.0.0.0" not in TEXT and "ufw --force reset" not in TEXT
    lock = TEXT.split("  lock)", 1)[1]
    order = ["tailnet_session ||", 'touch "$CLOSING"', "ufw delete allow 22/tcp", "firewall_locked ||",
             'touch "$LOCKED"', "systemctl enable --now ace-core"]  # fmt: skip
    assert [lock.index(step) for step in order] == sorted(lock.index(step) for step in order)
    assert 'if [ ! -f "$CLOSING" ]; then\n    ufw allow 22/tcp' in TEXT
    install = TEXT.split("  install)", 1)[1].split("\n    ;;\n", 1)[0]
    assert install.index("firewall") < install.index("install_packages")
    assert install.index("firewall_locked ||") < install.index("systemctl enable --now ace-core")


def test_ipv6_uses_ufw6_chains_like_the_real_server() -> None:
    """2026-10-17 on the Hetzner server: ufw names IPv6 chains ufw6-*; lock refused a correct firewall."""
    assert _locked(LOCKED) is True  # user6.rules + ip6tables in the ufw6 dialect
    # the wrong prefix in the IPv6 file is not „ours“ — fail closed, never loosened
    assert _locked(LOCKED, tamper={"user6.rules": USER_RULES}) is False
    assert _locked(LOCKED, tamper={"user6.rules": ipv6(HIDDEN_22)}) is False  # a hidden port 22, IPv6 dialect


# --- core.db encrypted at rest (SQLCipher, PLAN §12, M5d) ----------------------------------------------


def test_the_service_opens_core_db_only_encrypted() -> None:
    unit = TEXT.split('cat >"$UNIT" <<EOF', 1)[1].split("\nEOF", 1)[0]
    assert "ace-core --encrypted serve " in unit
    assert "core_db_key" in TEXT.split("CRED_NAMES=", 1)[1].split("\n", 1)[0]  # loaded into the unit


def test_install_creates_the_key_before_the_unit_and_converts_before_the_start() -> None:
    body = TEXT.split("\n  install)\n", 1)[1].split("\n    ;;\n", 1)[0]
    steps = ("stop_core", "install_code", "db_key", "install_service", "encrypt_db", "systemctl enable --now")
    order = [body.index(step) for step in steps]
    assert order == sorted(order)


def test_the_database_key_is_born_on_the_server_and_never_set_from_outside() -> None:
    assert (
        "core_db_key" not in TEXT.split("CRED_SETTABLE=", 1)[1].split("#", 1)[0]
    )  # the regex, not the comment
    for name in (
        "youtube_client_id",
        "youtube_client_secret",
        "youtube_refresh_token",
    ):  # posts with the PC off
        assert name in TEXT.split("CRED_SETTABLE=", 1)[1].split("#", 1)[0]
    creds = TEXT.split("\n  creds)\n", 1)[1].split("\n    ;;\n", 1)[0]
    assert "$CRED_SETTABLE" in creds and "$CRED_NAMES" not in creds


def test_the_core_wrapper_never_runs_the_service_or_a_conversion_while_it_runs() -> None:
    branch = TEXT.split("\n  core)\n", 1)[1].split("\n    ;;\n  *)", 1)[0]
    allowed = branch.split('case "${1:-}" in', 1)[1].split(")", 1)[0]
    assert allowed.split("|") == ["\n      enroll ", " revoke-device ", " telegram"]
    assert "encrypt_db" in branch and "core_stopped ||" in _function("encrypt_db")  # stops + waits first
    assert "flock" in _function("core_cmd")  # one ace-core command at a time
    wrapper = _function("core_cmd")
    assert "--encrypted" in wrapper and "LoadCredentialEncrypted=core_db_key" in wrapper


def test_db_key_writes_64_hex_digits_once_and_prints_nothing(tmp_path: Path) -> None:
    folder = tmp_path / "creds"
    script = f"""
set -euo pipefail
die() {{ echo "FEHLER: $*" >&2; exit 1; }}
systemd-creds() {{ [ "$1 $2 $3" = "encrypt --with-key=host --name=core_db_key" ] && cat >"$5"; }}
chmod() {{ :; }}
flock() {{ :; }}
install() {{ mkdir -p "${{@: -1}}"; }}
CREDS='{folder.as_posix()}'
DB_KEY="$CREDS/core_db_key.cred"
KEY_LOCK='{(tmp_path / "lock").as_posix()}'
db_key() {{{_function("db_key")}
}}
db_key
first="$(cat "$DB_KEY")"
db_key
[ "$(cat "$DB_KEY")" = "$first" ] || die "zweiter Aufruf hat den Schlüssel ersetzt"
"""
    result = subprocess.run([_bash(), "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and result.stderr == ""
    assert re.fullmatch(r"[0-9a-f]{64}", (folder / "core_db_key.cred").read_text())


@pytest.mark.parametrize(
    ("stop", "show", "state", "ok"),
    [(0, 0, "inactive", 0), (0, 0, "failed", 0), (0, 0, "deactivating", 1), (0, 0, "active", 1),
     (0, 0, "activating", 1), (0, 0, "", 1), (1, 0, "inactive", 1), (0, 1, "inactive", 1)],
)  # fmt: skip
def test_conversion_waits_for_a_really_stopped_core(stop: int, show: int, state: str, ok: int) -> None:
    script = f"""
systemctl() {{ if [ "$1" = stop ]; then return {stop}; fi; echo '{state}'; return {show}; }}
core_stopped() {{{_function("core_stopped")}
}}
core_stopped
"""
    assert subprocess.run([_bash(), "-c", script]).returncode == ok


def test_db_key_never_replaces_a_key_another_install_created_meanwhile(tmp_path: Path) -> None:
    folder = tmp_path / "creds"
    script = f"""
set -euo pipefail
die() {{ echo "FEHLER: $*" >&2; exit 1; }}
systemd-creds() {{ cat >"$5"; }}
chmod() {{ :; }}
install() {{ mkdir -p "${{@: -1}}"; }}
CREDS='{folder.as_posix()}'
DB_KEY="$CREDS/core_db_key.cred"
KEY_LOCK='{(tmp_path / "lock").as_posix()}'
# the other install wins the race: it publishes its key while this one waits for the lock
flock() {{ printf 'SCHLUESSEL-A' >"$DB_KEY"; }}
db_key() {{{_function("db_key")}
}}
db_key
"""
    result = subprocess.run([_bash(), "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (folder / "core_db_key.cred").read_text() == "SCHLUESSEL-A"
    assert sorted(p.name for p in folder.iterdir()) == ["core_db_key.cred"]  # no temp file left
    assert "flock -w 60 9" in _function("db_key") and 'ln "$tmp" "$DB_KEY"' in _function("db_key")


def test_a_further_youtube_channel_token_may_be_stored_and_nothing_else() -> None:
    """Noah 2026-12-09: `ace youtube server-token --channel yt-clips` → youtube_refresh_token__yt_clips."""
    import re

    for key in ("CRED_SETTABLE=", "CRED_NAMES="):
        pattern = TEXT.split(key, 1)[1].split("'", 2)[1]
        assert re.fullmatch(pattern.strip("^$"), "youtube_refresh_token__yt_clips")
        for bad in ("youtube_refresh_token__", "youtube_refresh_token__a;rm", "youtube_refresh_token__X1"):
            assert not re.fullmatch(pattern.strip("^$"), bad)
