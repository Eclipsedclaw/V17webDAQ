#!/usr/bin/env bash
# The CAEN USB device of the V1718 (also a V3718 or a desktop digitizer's own USB): why a DAQ program cannot reach
# the boards, and, as root, the access every DAQ program needs. build.sh runs the set-up on every build.
#
#   ./v1718_access.sh --check [--user NAME]   read only, no sudo: the driver (also for the next kernel), the V1718 on
#                                             the USB bus, its device, who may open it, udev rules that give it away
#   sudo ./v1718_access.sh [--user NAME]      the set-up: the group, NAME in it, V17webDAQ's udev rule, applied to
#                                             the V1718s plugged in; then the same check
#
#   --group NAME      the group that may open the V1718 (default: the one of the installed rule, else caen)
#   --user NAME       the account that must open it (default: the v17webdaq service's account; --check: else you)
#   --dry-run         with the set-up: say what it would change and change nothing (no root needed)
#   --rules-dir DIR   the folder of V17webDAQ's rule (default /etc/udev/rules.d)
#
# The rule (70-v17webdaq-v1718.rules) gives every device of CAEN's USB driver CAENUSBdrvB (/dev/v1718_N) to
# root:GROUP with mode 0660, and makes the link /dev/usb/v1718_N that CAEN's libraries open. ":=" makes the values
# final, so no later rule can give the device to one account. It does not rely on CAEN's own rule (10-CAEN-USB.rules,
# mode 0666), which CAEN's DKMS script deletes whenever the driver is removed. Rules of others are only reported,
# never changed; the driver is only checked, and the check prints the commands that repair it.
# Running it again changes nothing. Exit status: 0 ready, 1 a problem found (the FIX lines), 2 the set-up failed.
set -euo pipefail
export LC_ALL=C
group="" user="" check=0 dry=0 rules_dir=/etc/udev/rules.d
rule_name=70-v17webdaq-v1718.rules
# the system's places (the tests point them into a folder of their own)
sys_class="${V1718_SYS_CLASS:-/sys/class/usbmisc}"
dev_root="${V1718_DEV:-/dev}"
usb_bus="${V1718_USB_BUS:-/sys/bus/usb/devices}"
module_dir="${V1718_MODULE:-/sys/module/CAENUSBdrvB}"
unit="${V1718_UNIT:-/etc/systemd/system/v17webdaq.service}"
me="$(readlink -f "$0")"

fail() { echo "v1718_access.sh: $*" >&2; exit 2; }
while [ $# -gt 0 ]; do
    case "$1" in
        --check) check=1; shift ;;
        --group) group="${2:?--group needs a name}"; shift 2 ;;
        --user) user="${2:?--user needs an account}"; shift 2 ;;
        --dry-run) dry=1; shift ;;
        --rules-dir) rules_dir="${2:?--rules-dir needs a folder}"; shift 2 ;;
        -h|--help) awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"; exit 0 ;;
        *) fail "unknown option $1 (see --help)" ;;
    esac
done
rule_file="$rules_dir/$rule_name"
[ -n "$group" ] || group="$(sed -n 's/.*GROUP:="\([^"]*\)".*/\1/p' "$rule_file" 2>/dev/null | head -n 1 || true)"
group="${group:-caen}"
case "$group" in *[!a-z0-9_-]*) fail "--group: a group name (a-z, 0-9, _ and -), not '$group'" ;; esac
service_user="$(sed -n 's/^User=//p' "$unit" 2>/dev/null | head -n 1 || true)"
if [ -z "$user" ]; then
    user="$service_user"
    if [ -z "$user" ] && [ "$check" = 1 ]; then user="$(id -un)"; fi
fi
if [ -n "$user" ]; then id -u "$user" >/dev/null 2>&1 || fail "there is no account $user"; fi

rule_text() {
    echo "# Made by V17webDAQ's v1718_access.sh (build.sh runs it on every build): run it again instead of editing this."
    echo "# Every device of CAEN's USB driver CAENUSBdrvB (V1718, V3718, desktop digitizers) belongs to root:$group with"
    echo "# mode 0660, with the link /dev/usb/v1718_N that CAEN's libraries open. \":=\" is final: no later rule changes it."
    echo "SUBSYSTEM==\"usbmisc\", KERNEL==\"v1718_[0-9]*\", OWNER:=\"root\", GROUP:=\"$group\", MODE:=\"0660\", SYMLINK+=\"usb/%k\""
}
devices() { for d in "$sys_class"/v1718_*; do if [ -e "$d" ]; then basename "$d"; fi; done; }
devnode() { local n; n="$(sed -n 's/^DEVNAME=//p' "$sys_class/$1/uevent" 2>/dev/null)"; echo "$dev_root/${n:-$1}"; }
state() { stat -L -c '%U:%G %a' "$1" 2>/dev/null || echo missing; }     # e.g. root:caen 660
in_group() { id -nG "$1" 2>/dev/null | tr ' ' '\n' | grep -qx "$group"; }
installed() { dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q "ok installed"; }
tool() { command -v "$1" 2>/dev/null || { [ -x "/usr/sbin/$1" ] && echo "/usr/sbin/$1"; } || true; }   # /usr/sbin: not in users' PATH
run() { if [ "$dry" = 1 ]; then echo "  would run: $*"; else "$@"; fi; }

# ---- the set-up (root) ----
if [ "$check" = 0 ]; then
    [ "$dry" = 1 ] || [ "$(id -u)" = 0 ] || fail "the set-up needs root: sudo $me   (or $me --check, read only)"
    echo "Set-up of the V1718's device$([ "$dry" = 1 ] && echo ", dry run: nothing changes"):"
    if getent group "$group" >/dev/null; then
        echo "  the group $group is there"
    else
        echo "  the group $group: new"
        run groupadd --system "$group" || fail "groupadd $group failed"
    fi
    if [ -z "$user" ]; then
        echo "  no account given (--user) and no v17webdaq service: add accounts with  sudo usermod -aG $group NAME"
    elif in_group "$user"; then
        echo "  $user is in the group $group"
    else
        echo "  $user joins the group $group (a program has the group once it starts again: log in again, restart the service)"
        run usermod -aG "$group" "$user" || fail "usermod -aG $group $user failed"
    fi
    if [ -f "$rule_file" ] && rule_text | cmp -s - "$rule_file"; then
        echo "  the udev rule $rule_file is up to date"
    else
        echo "  the udev rule $rule_file: $([ -f "$rule_file" ] && echo "written again" || echo new)"
        if [ "$dry" = 1 ]; then
            rule_text | sed 's/^/    | /'
        else
            [ -d "$rules_dir" ] || fail "there is no folder $rules_dir"
            tmp="$(mktemp "$rules_dir/.$rule_name.XXXXXX")"      # not *.rules: udev skips it until it is complete
            if ! { rule_text > "$tmp" && chmod 644 "$tmp" && mv "$tmp" "$rule_file"; }; then
                rm -f "$tmp"; fail "cannot write $rule_file"
            fi
        fi
        run udevadm control --reload || fail "udevadm control --reload failed"
    fi
    # the V1718s plugged in now: a plain 'udevadm trigger' (action change) does not set the permissions again; add does
    triggered=0
    for name in $(devices); do
        node="$(devnode "$name")"
        if [ "$(state "$node")" != "root:$group 660" ] || [ ! -e "$dev_root/usb/$name" ]; then
            echo "  $name is $(state "$node"): the rule is applied to it"
            run udevadm trigger --action=add "$(readlink -f "$sys_class/$name")" || true
            triggered=1
        fi
    done
    if [ "$triggered" = 1 ]; then run udevadm settle --timeout=10 || true; fi
    echo
fi

# ---- the check (read only) ----
problems=0
ok()   { echo "  ok    $*"; }
note() { echo "  note  $*"; }
warn() { echo "  WARN  $*"; }
bad()  { echo "  FIX   $*"; problems=$((problems + 1)); }
echo "The V1718's device${user:+ for $user} (group $group):"

# 1. the driver, for this kernel and for the next one
kernel="$(uname -r)"
modinfo="$(tool modinfo)" dkms="$(tool dkms)"
if [ -d "$module_dir" ]; then
    ok "the driver CAENUSBdrvB is loaded (kernel $kernel)"
elif [ -n "$modinfo" ] && "$modinfo" -k "$kernel" CAENUSBdrvB >/dev/null 2>&1; then
    bad "the driver CAENUSBdrvB is built for $kernel but not loaded: sudo modprobe CAENUSBdrvB"
else
    bad "the driver CAENUSBdrvB is not built for the running kernel $kernel: sudo dkms autoinstall -k $kernel (with DKMS), or in CAEN's driver folder CAENUSBdrvB-*: sudo ./install.sh"
fi
if [ -n "$dkms" ]; then
    status="$("$dkms" status -m CAENUSBdrvB 2>/dev/null | grep -v '^Deprecated' || true)"
    if printf '%s\n' "$status" | grep -q ", $kernel, .*installed"; then
        ok "DKMS has the driver for $kernel and builds it again for every new kernel"
    elif [ -z "$status" ]; then
        warn "the driver is not in DKMS, so a kernel update loses it: in CAEN's driver folder CAENUSBdrvB-*: sudo ./install.sh"
    else
        warn "DKMS has the driver, but not installed for $kernel ($(printf '%s' "$status" | tr '\n' ';')): sudo dkms autoinstall -k $kernel"
    fi
else
    warn "no dkms: after every kernel update the driver has to be built again (sudo apt install dkms, then in CAEN's driver folder: sudo ./install.sh)"
fi
if [ ! -e "/lib/modules/$kernel/build" ]; then
    warn "no kernel headers for $kernel, which DKMS needs to build the driver: sudo apt install linux-headers-$kernel"
fi
if command -v dpkg-query >/dev/null 2>&1; then
    for flavour in amd64 generic; do      # Debian, Ubuntu: the package that brings every new kernel, and its headers
        if installed "linux-image-$flavour" && ! installed "linux-headers-$flavour"; then
            warn "every kernel update comes with linux-image-$flavour, but linux-headers-$flavour is missing: DKMS cannot build the driver for the next kernel (sudo apt install linux-headers-$flavour)"
        fi
    done
fi

# 2. the V1718 on the USB bus
found=""
for d in "$usb_bus"/*; do
    [ -f "$d/idVendor" ] || continue
    id="$(cat "$d/idVendor"):$(cat "$d/idProduct" 2>/dev/null)"
    case "$id" in 0547:1002|21e1:*) found="$found $id (at $(basename "$d"))" ;; esac
done
if [ -n "$found" ]; then ok "CAEN on the USB bus:$found"
else bad "no V1718 on the USB bus (lsusb shows 0547:1002 or 21e1:...): is the crate on and the USB cable in?"; fi

# 3. its device and the link CAEN's libraries open
names="$(devices)"
if [ -z "$names" ] && [ -n "$found" ] && [ -d "$module_dir" ]; then
    bad "the driver made no device for it: sudo dmesg | grep -i -E 'v1718|CAENUSB'; unplug the USB cable and plug it in again"
fi
for name in $names; do
    node="$(devnode "$name")" st="$(state "$(devnode "$name")")"
    owner="${st%%:*}" rest="${st#*:}"
    grp_="${rest%% *}" mode="${st##* }"
    m3="00$mode" && m3="${m3: -3}"                  # group and other digits: m3:1:1 and m3:2:1 (6 or 7: read+write)
    if [ "$st" = missing ]; then
        bad "$node is missing: sudo udevadm trigger --action=add $(readlink -f "$sys_class/$name")"
    elif [ "$grp_" = "$group" ] && [ "${m3:1:1}" -ge 6 ]; then
        ok "$node is $owner:$grp_ $mode"
    elif [ "${m3:2:1}" -ge 6 ]; then
        note "$node is $owner:$grp_ $mode: every account may open it (V17webDAQ's rule makes it root:$group 660)"
    else
        bad "$node is $owner:$grp_ $mode, not open to the group $group: sudo $me (a rule that gives it away is listed below)"
    fi
    if [ -e "$dev_root/usb/$name" ]; then ok "$dev_root/usb/$name is there (the path CAEN's libraries open)"
    else bad "$dev_root/usb/$name is missing, and CAEN's libraries open only that path: V17webDAQ's rule makes it (sudo $me)"; fi
done

# 4. the account: in the group, and the service's server started with the group (a program keeps the groups it started with)
if [ -n "$user" ]; then
    if in_group "$user"; then ok "$user is in the group $group"
    else bad "$user is not in the group $group: sudo usermod -aG $group $user (then $user logs in again and the service restarts)"; fi
    if [ "$user" = "$service_user" ] && command -v systemctl >/dev/null 2>&1; then
        pid="$(systemctl show -p MainPID --value v17webdaq 2>/dev/null || true)"
        gid="$(getent group "$group" | cut -d: -f3 || true)"
        if [ -n "$pid" ] && [ "$pid" != 0 ] && [ -n "$gid" ] && [ -r "/proc/$pid/status" ]; then
            if awk -v g="$gid" '/^(Gid|Groups):/ {for (i = 2; i <= NF; i++) if ($i == g) f = 1} END {exit !f}' "/proc/$pid/status"; then
                ok "the running v17webdaq service has the group $group"
            else
                bad "the running v17webdaq service (PID $pid) started without the group $group, so it cannot open the V1718: sudo systemctl restart v17webdaq (a run that is going goes on)"
            fi
        fi
    fi
    for name in $names; do
        node="$(devnode "$name")" can=""
        if [ "$user" = "$(id -un)" ]; then
            if [ -r "$node" ] && [ -w "$node" ]; then can=yes; else can=no; fi
        elif [ "$(id -u)" = 0 ] && [ "$dry" = 0 ]; then
            if runuser -u "$user" -- test -r "$node" -a -w "$node"; then can=yes; else can=no; fi
        fi
        if [ "$can" = yes ]; then ok "$user can open $node"; elif [ "$can" = no ]; then bad "$user cannot open $node now"; fi
    done
fi

# 5. the udev rules: V17webDAQ's, and every other one that sets the V1718's owner, group or mode
if [ ! -f "$rule_file" ]; then warn "V17webDAQ's rule $rule_file is not installed: sudo $me (build.sh does it)"
elif rule_text | cmp -s - "$rule_file"; then ok "V17webDAQ's rule $rule_file is up to date"
else warn "V17webDAQ's rule $rule_file is not this version's (or not for the group $group): sudo $me"; fi
dirs="$rules_dir"
if [ "$rules_dir" = /etc/udev/rules.d ]; then dirs="/etc/udev/rules.d /run/udev/rules.d /usr/lib/udev/rules.d /lib/udev/rules.d"; fi
seen=" "
for d in $dirs; do
    for f in "$d"/*.rules; do
        [ -f "$f" ] || continue
        base="$(basename "$f")"
        case "$seen" in *" $base "*) continue ;; esac      # /etc hides a file of the same name in /run and /lib
        seen="$seen$base "
        [ "$base" = "$rule_name" ] && continue
        while IFS= read -r hit; do
            lineno="${hit%%:*}" text="${hit#*:}" given="" n=0 final=0
            while IFS= read -r a; do
                n=$((n + 1))
                key="${a%%[:=]*}" val="${a#*\"}"
                val="${val%\"}"
                case "$key" in
                    OWNER) [ "$val" = root ] && continue ;;
                    GROUP) [ "$val" = "$group" ] && continue ;;
                    MODE) case "$val" in ''|*[!0-7]*) ;; *) [ "$((8#$val))" = 432 ] && continue ;; esac ;;   # 432 = 0660
                esac
                given="$given $a"
                case "$a" in *':='*) final=1 ;; esac
            done < <(printf '%s\n' "$text" | grep -o -E '(OWNER|GROUP|MODE)(:=|=)"[^"]*"' || true)
            [ "$n" -gt 0 ] || continue
            where="$f:$lineno (of $(stat -c %y "$f" | cut -c1-10))"
            if [ -z "$given" ]; then
                note "$where sets the same owner, group and mode: no conflict"
            elif [ "$final" = 0 ]; then
                if [ -f "$rule_file" ]; then note "$where sets$given: V17webDAQ's rule replaces that"
                else note "$where sets$given: that applies, as V17webDAQ's rule is not installed"; fi
            elif [ -f "$rule_file" ] && [[ "$base" > "$rule_name" ]]; then
                warn "$where sets$given, final: it comes after V17webDAQ's rule, so it changes nothing now, but it would give the V1718 away without it. It is not V17webDAQ's: ask whoever made it, then sudo rm $f"
            else
                bad "$where sets$given, final$([ -f "$rule_file" ] && echo ", and it comes before V17webDAQ's rule"): it decides who may open the V1718. It is not V17webDAQ's (this script never deletes it): ask whoever made it, then sudo rm $f and sudo $me"
            fi
        done < <(grep -n -v '^[[:space:]]*#' "$f" 2>/dev/null | grep -i -E 'v1718|0547.*1002|1002.*0547|usbmisc.*21e1|21e1.*usbmisc' || true)
    done
done

if [ "$problems" = 0 ]; then
    echo "The V1718's device is ready${user:+ for $user}."
    exit 0
fi
echo "$problems problem(s): the FIX lines say what to do. Then:  $me --check"
exit 1
