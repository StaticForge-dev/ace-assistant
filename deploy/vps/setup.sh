#!/usr/bin/env bash
set -euo pipefail

APP=/opt/ace/app
DATA=/var/lib/ace
ENV_FILE=/etc/ace/core.env
CLOSING=/etc/ace/ssh-closing  # lock was started: public SSH is never added again
LOCKED=/etc/ace/locked        # lock was VERIFIED: only the tailnet rules exist
UNIT=/etc/systemd/system/ace-core.service
PORT=8770
CREDS=/etc/ace/creds
CRED_NAMES='^(telegram_bot_token|groq_api_key|anthropic_api_key|core_db_key|shopify_client_id|shopify_client_secret|youtube_client_id|youtube_client_secret|youtube_refresh_token(__[a-z0-9_]{2,32})?|mail_imap_host|mail_user|mail_password)$'  # the only secrets the server holds
CRED_SETTABLE='^(telegram_bot_token|groq_api_key|anthropic_api_key|shopify_client_id|shopify_client_secret|youtube_client_id|youtube_client_secret|youtube_refresh_token(__[a-z0-9_]{2,32})?|mail_imap_host|mail_user|mail_password)$'  # from the PC over STDIN; core_db_key is born here, never sent
DB_KEY="$CREDS/core_db_key.cred"

die() { echo "FEHLER: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "bitte als root ausführen"
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || die "nur für Ubuntu gedacht (gefunden: ${ID:-?})"

# The only rules allowed once locked (`ufw status verbose`, both address families).
OURS='^Anywhere( \(v6\))? on tailscale0[[:space:]]+ALLOW IN[[:space:]]+Anywhere( \(v6\))?$'

firewall_locked() {  # allowlist, fails closed: any error, unknown row or missing header = not locked
  local out line rule active=0 deny=0 started=0 seen=0
  out="$(LC_ALL=C ufw status verbose)" || return 1
  while IFS= read -r line; do
    if [ "$started" -eq 0 ]; then
      [ "$line" = "Status: active" ] && active=1
      case "$line" in "Default: deny (incoming)"*) deny=1 ;; --*) started=1 ;; esac
      continue
    fi
    rule="${line%%#*}"                         # a row's trailing "# comment"
    rule="${rule%"${rule##*[![:space:]]}"}"    # trailing blanks
    [ -n "$rule" ] || continue
    [[ "$rule" =~ $OURS ]] || return 1
    seen=$((seen + 1))
  done <<<"$out"
  [ "$active" -eq 1 ] && [ "$deny" -eq 1 ] && [ "$started" -eq 1 ] && [ "$seen" -ge 1 ] || return 1
  base_rules_untouched
}

UFW_SHARE=/usr/share/ufw  # the package's templates (dpkg-tracked)
UFW_ETC=/etc/ufw          # the live copies ufw loads — NOT dpkg-tracked, so compared byte for byte

base_rules_untouched() {  # rules `ufw status` does not show live in these files: they must be the package's own
  local f out rc=0
  for f in before.rules before6.rules after.rules after6.rules; do
    [ -r "$UFW_SHARE/$f" ] && [ -r "$UFW_ETC/$f" ] || return 1
    cmp -s "$UFW_SHARE/$f" "$UFW_ETC/$f" || return 1
  done
  for f in before.init after.init; do  # optional hooks ufw runs: absent is fine, changed is not
    [ -e "$UFW_ETC/$f" ] || continue
    cmp -s "$UFW_SHARE/$f" "$UFW_ETC/$f" || return 1
  done
  # the templates themselves and the conffiles: dpkg's own checksums. 0 = all fine, 1 = differences found,
  # anything else (or a "dpkg:" diagnostic) = verification did not run → not locked
  out="$(LC_ALL=C dpkg --verify ufw 2>&1)" || rc=$?
  [ "$rc" -le 1 ] || return 1
  [[ "$out" == *"dpkg:"* ]] && return 1
  local touched="$UFW_SHARE/|/etc/default/ufw|$UFW_ETC/sysctl\\.conf"
  [[ "$out" =~ $touched ]] && return 1  # no pipeline: a SIGPIPE under pipefail must never read as "fine"
  [ "$(dpkg-query -W -f='${Status}' ufw 2>/dev/null)" = "install ok installed" ] || return 1
  user_rules_only_ours "$UFW_ETC/user.rules" ufw && user_rules_only_ours "$UFW_ETC/user6.rules" ufw6 || return 1
  kernel_input_only_ufw iptables ufw && kernel_input_only_ufw ip6tables ufw6
}

# `ufw status` shows rules from metadata comments; the rule lines themselves can say something else
# (Codex round 6). Allowlist over every jump in user*.rules: only LOG/REJECT/RETURN/DROP, plus exactly
# these two ACCEPTs — the tailnet rule and ufw's own rate-limit helper chain.
USER_ACCEPTS='^(-A ufw-user-input -i tailscale0 -j ACCEPT|-A ufw-user-limit-accept -j ACCEPT)$'

user_rules_only_ours() {  # $1 = file, $2 = chain prefix: ufw (IPv4) or ufw6 (IPv6)
  local line rest target ours=0 p="${2:-ufw}"
  [ "$p" = ufw ] || [ "$p" = ufw6 ] || return 1
  local accepts="${USER_ACCEPTS//ufw-/$p-}" mine="-A $p-user-input -i tailscale0 -j ACCEPT"
  [ -r "$1" ] || return 1
  local glued='(^|[[:space:]])-[jg][^[:space:]]'
  while IFS= read -r line; do
    # only plain spaces: a tab or other control character is a separator to iptables-restore (Codex r8)
    [[ "$line" == *[$'\t\r\v\f']* ]] && return 1
    case "$line" in
      "" | "#"* | "*filter" | ":$p-"* | "COMMIT") continue ;;    # structure ufw itself writes
      "-A "* | "-I "*) ;;                                           # rules, never indented
      *) return 1 ;;                                                # anything else: not ours
    esac
    [[ "$line" == "-A $p-user-"* || "$line" == "-A $p-after-logging-"* || "$line" == "-A $p-logging-"* \
       || "$line" == "-I $p-logging-deny "* ]] || return 1
    # exactly ONE " -j " and no goto, long or glued forms (--jump, --ju, -jACCEPT): a comment or log prefix
    # can never fake the target (Codex r7/r8)
    [[ "$line" == *" -g "* || "$line" == *"--j"* || "$line" == *"--g"* || "$line" =~ $glued ]] && return 1
    rest="${line#* -j }"
    [[ "$rest" != "$line" && "$rest" != *" -j "* ]] || return 1
    target="${rest%% *}"
    case "$target" in
      LOG|REJECT|RETURN|DROP) ;;
      *) [[ "$line" =~ $accepts ]] || return 1 ;;
    esac
    [ "$line" = "$mine" ] && ours=$((ours + 1))
    [[ "$line" == "-A $p-user-input "* && "$line" != "$mine" ]] && return 1
  done <"$1"
  [ "$ours" -eq 1 ]
}

kernel_input_only_ufw() {  # what the kernel really does: INPUT drops by default, jumps only into ufw/tailscale
  local out line p="${2:-ufw}"  # $2 = chain prefix: ufw (iptables) or ufw6 (ip6tables)
  [ "$p" = ufw ] || [ "$p" = ufw6 ] || return 1
  out="$(LC_ALL=C "$1" -S INPUT 2>/dev/null)" || return 1
  [ -n "$out" ] || return 1
  while IFS= read -r line; do
    case "$line" in
      "-P INPUT DROP") ;;
      "-A INPUT -j ts-input") ts_input_only_tailnet "$1" || return 1 ;;
      "-A INPUT -j $p-"*) [[ "$line" =~ ^-A\ INPUT\ -j\ $p-[a-z0-9-]+$ ]] || return 1 ;;
      *) return 1 ;;
    esac
  done <<<"$out"
  [[ "$out" == *"-P INPUT DROP"* ]]
}

ts_input_only_tailnet() {  # Tailscale's own chain: accepts only tailscale0, loopback and its WireGuard UDP port
  local out line
  out="$(LC_ALL=C "$1" -S ts-input 2>/dev/null)" || return 1
  while IFS= read -r line; do
    case "$line" in
      "-N ts-input") ;;
      *" -j DROP"|*" -j RETURN") [[ "$line" == "-A ts-input "* ]] || return 1 ;;
      *" -j ACCEPT")
        [[ "$line" == "-A ts-input -i tailscale0 -j ACCEPT" || "$line" =~ ^-A\ ts-input\ -s\ [0-9a-f.:]+/(32|128)\ -i\ lo\ -j\ ACCEPT$ \
           || "$line" =~ ^-A\ ts-input\ -p\ udp\ -m\ udp\ --dport\ 41641\ -j\ ACCEPT$ ]] || return 1 ;;  # WireGuard
      *) return 1 ;;
    esac
  done <<<"$out"
}

stop_core() {  # maintenance starts with the core off and unmarked; only a verified firewall turns it on again
  rm -f "$LOCKED" || true  # even if that fails: stop the core anyway
  if [ -f "$UNIT" ]; then
    systemctl disable --now ace-core >/dev/null 2>&1 || die "ace-core ließ sich nicht stoppen"
  fi
}

refuse_and_stop() {  # a failed check must not leave an older core running behind a firewall we cannot vouch for
  rm -f "$LOCKED"
  systemctl disable --now ace-core >/dev/null 2>&1 || true
  die "$1"
}

firewall() {
  # never `ufw reset`: the firewall stays active while rules are added (idempotent)
  command -v ufw >/dev/null || { apt-get update -q && apt-get install -y -q ufw; }
  # access rules FIRST: a policy change on an active ufw flushes its chains (never strand this SSH session)
  ufw allow in on tailscale0
  if [ ! -f "$CLOSING" ]; then
    ufw allow 22/tcp comment "SSH oeffentlich - nur bis setup.sh lock"
  fi
  ufw default deny incoming
  ufw default allow outgoing
  ufw --force enable
}

tailnet_session() {  # this SSH session reached THIS server's Tailscale address (exact match, not a prefix)
  local client _cport server _sport own
  read -r client _cport server _sport <<<"${SSH_CONNECTION:-}"
  [ -n "$server" ] || return 1
  [ -n "$client" ] || return 1
  for own in $(tailscale ip 2>/dev/null); do
    [ "$own" = "$server" ] && return 0
  done
  return 1
}

install_packages() {
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q
  apt-get install -y -q git curl ca-certificates unattended-upgrades sqlite3 pipx
  dpkg-reconfigure -f noninteractive unattended-upgrades
  # Tailscale aus dem signierten Paket-Repo (keine Skripte aus dem Netz ausführen)
  install -d -m 0755 /usr/share/keyrings
  curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.noarmor.gpg" \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.tailscale-keyring.list" \
    -o /etc/apt/sources.list.d/tailscale.list
  apt-get update -q
  apt-get install -y -q tailscale
  systemctl enable --now tailscaled
}

install_code() {
  local bundle="$1"
  [ -f "$bundle" ] || die "Git-Bundle fehlt: $bundle (am PC: git bundle create ace.bundle HEAD)"
  id ace >/dev/null 2>&1 || useradd --system --home-dir /opt/ace --shell /usr/sbin/nologin ace
  install -d -o ace -g ace -m 0750 /opt/ace
  install -d -o ace -g ace -m 0700 "$DATA"
  install -d -m 0755 /etc/ace
  install -m 0600 -o ace -g ace "$bundle" /opt/ace/ace.bundle  # /root is not readable for ace
  if [ -d "$APP/.git" ]; then
    runuser -u ace -- git -C "$APP" bundle verify --quiet /opt/ace/ace.bundle || die "Git-Bundle kaputt"
    runuser -u ace -- git -C "$APP" fetch --quiet /opt/ace/ace.bundle HEAD
    runuser -u ace -- git -C "$APP" checkout --quiet --detach FETCH_HEAD
  else
    # a clone checks the bundle itself (``git bundle verify`` needs an existing repository)
    runuser -u ace -- git clone --quiet /opt/ace/ace.bundle "$APP" || die "Git-Bundle kaputt"
  fi
  rm -f /opt/ace/ace.bundle
  # uv nur für den Nutzer ace, genau die Lock-Stände, nur ace-core (keine Windows-Pakete)
  if [ ! -x /opt/ace/.local/bin/uv ]; then
    runuser -u ace -- env HOME=/opt/ace pipx install uv >/dev/null
  fi
  runuser -u ace -- env HOME=/opt/ace bash -c "cd '$APP' && /opt/ace/.local/bin/uv sync --frozen --no-dev --package ace-core"
}

cred_lines() {  # one LoadCredentialEncrypted= per stored secret (systemd refuses to start on a missing file)
  local f name
  for f in "$CREDS"/*.cred; do
    [ -f "$f" ] || continue
    name="$(basename "$f" .cred)"
    [[ "$name" =~ $CRED_NAMES ]] || continue
    printf 'LoadCredentialEncrypted=%s:%s\n' "$name" "$f"
  done
}

KEY_LOCK=/run/ace-dbkey.lock  # two installs at once: only one may ever create the key

db_key() {  # once: a random SQLCipher key for core.db, encrypted with the host key; never printed or sent
  [ -f "$DB_KEY" ] && return 0
  install -d -m 0700 "$CREDS"
  (  # subshell: umask and the lock end with it; die leaves it non-zero, set -e stops the caller
    flock -w 60 9 || die "Schlüssel-Sperre nicht frei (läuft ein zweites setup.sh?)"
    [ -f "$DB_KEY" ] && exit 0  # someone else created it while we waited: never replace a published key
    umask 077
    tmp="$DB_KEY.new.$$"
    key="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
    [[ "$key" =~ ^[0-9a-f]{64}$ ]] || die "Zufalls-Schlüssel für core.db fehlgeschlagen"
    printf '%s' "$key" | systemd-creds encrypt --with-key=host --name=core_db_key - "$tmp" \
      || { rm -f "$tmp"; die "Verschlüsseln des Datenbank-Schlüssels fehlgeschlagen"; }
    unset key
    chmod 0600 "$tmp"
    ln "$tmp" "$DB_KEY" || { rm -f "$tmp"; die "Datenbank-Schlüssel existiert schon — nichts ersetzt"; }  # no-clobber
    rm -f "$tmp"
  ) 9>"$KEY_LOCK"
}

MAINT=/run/ace-maintenance.lock  # every ace-core command from here runs alone (never two at once)

core_cmd() {  # ace-core as user ace WITH the database key (a transient unit: systemd decrypts it for it only)
  flock -w 60 "$MAINT" \
  systemd-run --quiet --wait --pipe --collect --uid=ace --gid=ace -p UMask=0077 -p WorkingDirectory="$APP" \
    -p Environment=LOGURU_DIAGNOSE=NO -p Environment=LOGURU_BACKTRACE=NO \
    -p LoadCredentialEncrypted=core_db_key:"$DB_KEY" \
    -- "$APP/.venv/bin/ace-core" --db "$DATA/core.db" --encrypted "$@"
}

core_stopped() {  # `systemctl stop` waits for the stop; then only an explicit inactive/failed counts (fail closed)
  local state
  systemctl stop ace-core >/dev/null 2>&1 || return 1
  state="$(systemctl show -p ActiveState --value ace-core 2>/dev/null)" || return 1
  case "$state" in
    inactive | failed) return 0 ;;
    *) return 1 ;;
  esac
}

encrypt_db() {  # an old plain core.db becomes SQLCipher once; afterwards every run just proves the key
  local out
  db_key
  core_stopped || die "ace-core lässt sich nicht anhalten — core.db bleibt, wie sie ist"
  [ ! -e "$DATA/core.db" ] || chown ace:ace "$DATA/core.db"
  out="$(core_cmd db encrypt)" || die "core.db ließ sich nicht verschlüsseln/öffnen — ace-core bleibt gestoppt (alte Datei unverändert)"
  echo "$out"
  if [ "$out" = "core.db: verschlüsselt" ]; then
    # the old plain file's blocks are free now: hand them back to the storage (best effort — on virtual disks
    # nothing guarantees they are wiped; see docs/ENTSCHEIDUNGEN.md, SQLCipher)
    fstrim -a >/dev/null 2>&1 || true
  fi
}

install_service() {
  cat >"$UNIT" <<EOF
[Unit]
Description=Ace 2.0 Core (Link, Artefakte)
After=network-online.target tailscaled.service
Wants=network-online.target
Requires=tailscaled.service

[Service]
User=ace
Group=ace
EnvironmentFile=$ENV_FILE
# no variable values or tracebacks of locals in the journal (secrets, message contents)
Environment=LOGURU_DIAGNOSE=NO
Environment=LOGURU_BACKTRACE=NO
WorkingDirectory=$APP
$(cred_lines)
ExecStart=$APP/.venv/bin/ace-core --encrypted serve --host \${ACE_TAILSCALE_IP} --port $PORT --data $DATA
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
ReadWritePaths=$DATA
UMask=0077

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
}

case "${1:-}" in
  install)
    stop_core  # FIRST: any failure below leaves the core stopped, never running behind an unchecked firewall
    [ -n "${2:-}" ] || die "Aufruf: bash setup.sh install /root/ace.bundle"
    firewall
    install_packages
    install_code "$2"
    db_key            # before the unit: it loads core_db_key, and systemd refuses a missing credential file
    install_service
    encrypt_db        # the core is still stopped (stop_core above)
    if [ -f "$CLOSING" ]; then
      firewall_locked || refuse_and_stop "Firewall ist nicht im Sperr-Zustand — ace-core gestoppt; bitte im Tailnet: bash setup.sh lock"
      touch "$LOCKED"
      systemctl enable --now ace-core
      sleep 2  # as in lock: a core that dies at once must not read as „neu gestartet“
      systemctl is-active --quiet ace-core || die "ace-core läuft nicht (journalctl -u ace-core)"
      echo "Update fertig, Firewall geprüft, ace-core neu gestartet."
    else
      echo
      echo "Fertig (Schritt 1). Jetzt:  tailscale up  — den Link im Browser bestätigen (Noah)."
      echo "Dann vom PC:  ssh root@<tailscale-ip>  und IN DIESER SITZUNG:  bash setup.sh lock"
    fi
    ;;
  lock)
    stop_core  # FIRST, as in install
    ip4="$(tailscale ip -4 2>/dev/null | head -n1)"
    case "$ip4" in 100.*) ;; *) die "Tailscale ist nicht verbunden (tailscale up)" ;; esac
    tailnet_session || die "bitte über das Tailnet einloggen (ssh root@$ip4) und lock IN DIESER Sitzung ausführen — \
nur so ist bewiesen, dass der Rückweg über Tailscale funktioniert"
    umask 077
    printf 'ACE_TAILSCALE_IP=%s\n' "$ip4" >"$ENV_FILE"
    touch "$CLOSING"  # from here on, install never adds public SSH again
    ufw delete allow 22/tcp >/dev/null 2>&1 || true  # our own rule; whether all is closed decides the check
    ufw --force enable
    firewall_locked || refuse_and_stop "Firewall hat noch andere Regeln als das Tailnet (LC_ALL=C ufw status verbose) — \
bitte von Hand entfernen (ufw status numbered, ufw delete <Nr>) und lock erneut ausführen"
    touch "$LOCKED"
    systemctl enable --now ace-core
    sleep 2
    systemctl is-active --quiet ace-core || die "ace-core läuft nicht (journalctl -u ace-core)"
    echo
    echo "Öffentliches SSH ist zu (geprüft: nur Tailnet-Regeln). Core: http://$ip4:$PORT (nur im Tailnet)."
    echo "PC anmelden:  bash setup.sh core enroll desktop-noah <PC-Name>"
    ;;
  backup-key)
    key="${2:-}"
    [[ "$key" =~ ^age1[02-9ac-hj-np-z]{58}$ ]] || die "Aufruf: bash setup.sh backup-key age1… (öffentlicher Schlüssel von \`ace core-backup key\` auf dem PC)"
    # the same parser the core uses (load_recipient): a key with a wrong checksum never replaces a working one
    "$APP/.venv/bin/python" -c 'import sys; from pyrage import x25519; x25519.Recipient.from_str(sys.argv[1])' \
      "$key" 2>/dev/null || die "kein gültiger age-Schlüssel (Tippfehler?) — der bisherige bleibt"
    install -d -m 0755 /etc/ace
    printf '%s\n' "$key" >/etc/ace/backup_recipient.new
    chmod 0644 /etc/ace/backup_recipient.new
    mv -f /etc/ace/backup_recipient.new /etc/ace/backup_recipient  # root's file: Ace cannot redirect its backups
    echo "Backup-Schlüssel gesetzt. Der PC holt ab jetzt verschlüsselte Sicherungen (lesen kann sie nur der PC)."
    ;;
  creds)
    name="${2:-}"
    [[ "$name" =~ $CRED_SETTABLE ]] || die "Aufruf: … | bash setup.sh creds telegram_bot_token|groq_api_key|anthropic_api_key|shopify_client_id|shopify_client_secret|youtube_client_id|youtube_client_secret|youtube_refresh_token[__<kanal>]|mail_imap_host|mail_user|mail_password (Wert über STDIN)"
    [ ! -t 0 ] || die "den Wert bitte über STDIN schicken, nie tippen oder als Argument (Shell-Verlauf)"
    install -d -m 0700 "$CREDS"
    umask 077
    # in memory only (never an argument: arguments are visible in ps)
    if [ "$name" = mail_password ]; then
      value="$(cat)"; value="${value%$'\r'}"  # a password may hold spaces: only the line end goes
    else
      value="$(tr -d '[:space:]')"
    fi
    [ -n "$value" ] || die "leerer Wert — nichts gespeichert, der bisherige bleibt"
    # --with-key=host: the CAX11 has no TPM; the host key never leaves /var/lib/systemd (root only)
    printf '%s' "$value" | systemd-creds encrypt --with-key=host --name="$name" - "$CREDS/$name.cred.new" \
      || die "Verschlüsseln fehlgeschlagen"
    unset value
    chmod 0600 "$CREDS/$name.cred.new"
    mv -f "$CREDS/$name.cred.new" "$CREDS/$name.cred"
    install_service
    systemctl try-restart ace-core  # only if it already runs (the firewall checks stay with install/lock)
    echo "$name verschlüsselt gespeichert; ace-core lädt es beim (Neu-)Start."
    ;;
  core)
    shift
    [ -f "$DB_KEY" ] || die "noch kein Datenbank-Schlüssel — erst: bash setup.sh install /root/ace.bundle"
    case "${1:-}" in
      enroll | revoke-device | telegram) ;;
      db)
        [ "${2:-}" = encrypt ] || die "Aufruf: bash setup.sh core db encrypt"
        encrypt_db  # stops the core first (and waits); it stays off — start it again with install or by hand
        echo "ace-core ist gestoppt. Wieder an: systemctl start ace-core"
        exit 0
        ;;
      *) die "Aufruf: bash setup.sh core enroll <gerät> <tailscale-name> | revoke-device <gerät> | telegram pair|owner <chat-id> | db encrypt" ;;
    esac
    core_cmd "$@"
    ;;
  *)
    die "Aufruf: bash setup.sh install /root/ace.bundle | lock | backup-key age1… | creds <name> (über STDIN) | core <befehl>"
    ;;
esac
